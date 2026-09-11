"""Simulation engine: drives every route bot against live market data.

Polling is two-tiered, which is how a real system with a request budget has
to work and is what keeps a tick's latency independent of the route count:

*Tier 1, every tick.*  One ``allTickers`` call returns top of book for every
KuCoin market, and one batched DexScreener call per chain refreshes every
pool's reserves.  Two to a dozen requests, regardless of how many routes are
under simulation.  Each bot screens itself against that cheap view.

*Tier 2, only where it matters.*  Routes that the screen flags -- a gap wide
enough to cross, or a resting quote the market has traded through -- get
their full level-2 books fetched and are priced exactly.  The number of such
fetches per tick is capped, so a burst of simultaneous opportunities degrades
into a queue rather than into rate-limit errors.

This mirrors the paper's own architecture, where a cheap monitoring loop
(step 3) runs continuously and the expensive execution path (step 5) fires
only on a trigger.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from ..config import Config
from ..core.models import Route, Strategy
from ..exchanges.dexscreener import DexScreenerClient
from ..exchanges.kucoin import KuCoinClient
from .bot import RouteBot, TradeRecord

logger = logging.getLogger(__name__)


@dataclass
class TickReport:
    """What one monitoring cycle observed and did."""

    index: int
    timestamp: float
    duration_seconds: float
    routes_screened: int
    routes_evaluated: int
    trades: int
    profit_usd: float
    pools_refreshed: int
    books_fetched: int


@dataclass
class SimulationResult:
    """Outcome of a full run."""

    bots: dict[str, RouteBot]
    ticks: list[TickReport] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    config: Config | None = None

    @property
    def duration_seconds(self) -> float:
        return max(0.0, self.ended_at - self.started_at)

    @property
    def trades(self) -> list[TradeRecord]:
        records: list[TradeRecord] = []
        for bot in self.bots.values():
            records.extend(bot.trades)
        return sorted(records, key=lambda record: record.timestamp)

    @property
    def total_profit_usd(self) -> float:
        return sum(bot.realised_profit_usd for bot in self.bots.values())


class SimulationEngine:
    """Runs the monitoring loop until the configured duration elapses."""

    def __init__(
        self,
        routes: list[Route],
        kucoin: KuCoinClient,
        dexscreener: DexScreenerClient,
        config: Config,
        max_book_fetches_per_tick: int = 24,
    ) -> None:
        self.config = config
        self.kucoin = kucoin
        self.dexscreener = dexscreener
        self.routes = {route.route_id: route for route in routes}
        self.bots = {
            route.route_id: RouteBot(route, config) for route in routes
        }
        self.max_book_fetches_per_tick = max_book_fetches_per_tick
        self._pool_by_address = {
            route.pool.pair_address.lower(): route.pool for route in routes
        }

    async def run(self, on_tick=None) -> SimulationResult:
        """Poll, screen, execute, repeat."""
        result = SimulationResult(
            bots=self.bots, started_at=time.time(), config=self.config
        )
        duration = self.config.runtime.duration_seconds
        interval = self.config.runtime.poll_interval_seconds
        deadline = result.started_at + duration if duration > 0 else float("inf")

        index = 0
        try:
            while time.time() < deadline:
                tick_started = time.monotonic()
                report = await self._tick(index)
                result.ticks.append(report)
                if on_tick is not None:
                    on_tick(report, result)
                index += 1

                elapsed = time.monotonic() - tick_started
                if time.time() >= deadline:
                    break
                await asyncio.sleep(max(0.0, interval - elapsed))
        except asyncio.CancelledError:
            logger.info("simulation cancelled after %d ticks", index)
            raise
        finally:
            result.ended_at = time.time()

        return result

    async def _tick(self, index: int) -> TickReport:
        started = time.monotonic()
        now = time.time()

        tickers, pools = await asyncio.gather(
            self.kucoin.fetch_tickers(),
            self.dexscreener.refresh_pools(
                [route.pool for route in self.routes.values()]
            ),
        )

        bridge_prices = _bridge_prices(tickers)
        signals = []
        for route_id, bot in self.bots.items():
            route = self.routes[route_id]
            pool_record = pools.get(route.pool.pair_address.lower())
            if pool_record is not None:
                route.pool = _preserve_orientation(route.pool, pool_record)
            ticker = tickers.get(route.cex_symbol)
            if ticker is None:
                continue
            bridge_price = _bridge_price_for(route, bridge_prices)
            if route.strategy is Strategy.TRIANGULAR and bridge_price <= 0:
                continue

            signal = bot.screen(
                pool=route.pool.to_pool(),
                top_bid=_to_float(ticker.get("buy")),
                top_ask=_to_float(ticker.get("sell")),
                bridge_price_usd=bridge_price,
                now=now,
            )
            if signal.needs_execution:
                signals.append((signal.edge_bps, route_id, bridge_price))

        signals.sort(reverse=True)
        selected = signals[: self.max_book_fetches_per_tick]

        symbols: set[str] = set()
        for _, route_id, _ in selected:
            symbols.update(self.routes[route_id].cex_symbols)
        books = await self.kucoin.fetch_orderbooks(
            sorted(symbols), self.config.runtime.orderbook_depth
        )

        trades = 0
        profit = 0.0
        for _, route_id, bridge_price in selected:
            route = self.routes[route_id]
            token_book = books.get(route.cex_symbol)
            if token_book is None:
                continue
            bridge_book = (
                books.get(route.bridge_symbol) if route.bridge_symbol else None
            )
            records = self.bots[route_id].evaluate(
                pool=route.pool.to_pool(),
                token_book=token_book,
                bridge_book=bridge_book,
                bridge_price_usd=bridge_price,
                now=now,
            )
            trades += len(records)
            profit += sum(record.profit_usd for record in records)

        return TickReport(
            index=index,
            timestamp=now,
            duration_seconds=time.monotonic() - started,
            routes_screened=len(self.bots),
            routes_evaluated=len(selected),
            trades=trades,
            profit_usd=profit,
            pools_refreshed=len(pools),
            books_fetched=len(books),
        )


def _preserve_orientation(current, refreshed):
    """Fold refreshed reserves into a pool without losing its orientation.

    A refreshed record comes back in the feed's own base/quote order, which
    may be the reverse of how the route uses it.  Re-orienting by address
    keeps the route's base token fixed; if the refresh cannot be matched the
    previous snapshot is retained rather than silently flipping the pair.
    """
    from ..discovery.pools import orient_to_token

    oriented = orient_to_token(refreshed, current.base_address)
    return oriented if oriented is not None else current


def _bridge_prices(tickers: dict[str, dict]) -> dict[str, float]:
    """Mid price in USDT for every market, keyed by base currency."""
    prices: dict[str, float] = {}
    for symbol, ticker in tickers.items():
        if not symbol.endswith("-USDT"):
            continue
        bid = _to_float(ticker.get("buy"))
        ask = _to_float(ticker.get("sell"))
        if bid > 0 and ask > 0:
            prices[symbol[: -len("-USDT")]] = 0.5 * (bid + ask)
    return prices


def _bridge_price_for(route: Route, prices: dict[str, float]) -> float:
    if route.strategy is not Strategy.TRIANGULAR:
        return 1.0
    if not route.bridge_symbol:
        return 0.0
    return prices.get(route.bridge_symbol[: -len("-USDT")], 0.0)


def _to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
