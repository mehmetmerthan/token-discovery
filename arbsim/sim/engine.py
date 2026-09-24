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
from collections import deque
from dataclasses import dataclass, field

from ..config import Config
from ..core.costs import CHAIN_NATIVE_SYMBOL, gas_for, gas_usd_from_price
from ..core.models import DexPool, Route, Strategy
from ..exchanges.dexscreener import DexScreenerClient
from ..exchanges.evm_rpc import EvmRpcClient
from ..exchanges.kucoin import KuCoinClient, fees_from_ticker
from .bookmemory import BookMemory
from .bot import RouteBot, TradeRecord
from .drift import MAX_POOLED_SAMPLES

logger = logging.getLogger(__name__)

GAS_STALE_REFRESHES = 3
"""How many failed refreshes in a row a chain's last good gas reading may
stand in for (about 30 minutes at the default 600 s) before the static
table is used. The fourth failure, or a reading more than one interval
older than that, goes to the table."""


@dataclass
class TickReport:
    """What one monitoring cycle observed and did."""

    index: int
    timestamp: float
    duration_seconds: float
    routes_screened: int
    routes_evaluated: int
    trades: int
    trade_profit_usd: float
    """The cycle's trades, gross of inventory transfers. It was called
    ``profit_usd``, the key report.json uses for net, and a run that paid a
    $1.00 withdrawal showed $4.39 summed here against $3.39 net."""
    pools_refreshed: int
    books_fetched: int
    chain_confirmed: int = 0
    transfer_cost_usd: float = 0.0
    """Withdrawal fees and transfer gas paid during the cycle."""
    running_net_usd: float = 0.0
    """The run's net profit so far, transfers taken out: the figure the
    final report and ``SimulationResult.total_profit_usd`` give."""

    @property
    def net_profit_usd(self) -> float:
        """The cycle's trades less the transfers it paid for."""
        return self.trade_profit_usd - self.transfer_cost_usd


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
        max_book_fetches_per_tick: int | None = None,
        rpc: EvmRpcClient | None = None,
    ) -> None:
        self.config = config
        self.kucoin = kucoin
        self.dexscreener = dexscreener
        self.rpc = rpc if config.rpc.enabled else None
        # Skipping is only meaningful when confirmation is actually possible.
        self._require_confirmation = (
            config.rpc.require_confirmation and self.rpc is not None
        )
        self.confirmed_count = 0
        self.unconfirmed_skips = 0
        self.unreadable_pool_routes: set[str] = set()
        self.failed_ticks = 0
        self.consecutive_failures = 0
        self.max_consecutive_failures = 20
        self.checkpointer = None
        self.significant_divergences = 0
        self.confirmation_divergences: list[float] = []
        self.unsupported_chain_routes: set[str] = set()
        self._observe_next: set[str] = set()
        """Routes confirmed this cycle with an open gap: read again next cycle."""
        self.followup_confirmations = 0
        self.max_followups_per_tick = 16
        self._transfer_status_checked_at = 0.0
        self.transfer_status_changes = 0
        """Assets the exchange enabled or suspended while the run was on."""
        self.routes = {route.route_id: route for route in routes}
        self.book_memories: dict[str, BookMemory] = {}
        """One memory per exchange market, shared by every route on it.

        Per-bot memories let two routes on one market each take the same
        resting order in the same cycle (TWT-USDT in runs/real1: a
        triangular and a two-point trade selling into the same bids in one
        second). Routes are evaluated one after another, and a route's
        fills are recorded as it settles, so the next route on the market
        sees the book less what the first one took."""
        self.drift_pool: deque = deque(maxlen=MAX_POOLED_SAMPLES)
        """Every route's conditional drift samples, for routes short of their own."""
        self.bots = {
            route.route_id: RouteBot(
                route,
                config,
                book_memories=self.book_memories,
                drift_pool=self.drift_pool,
            )
            for route in routes
        }
        self._gas_checked_at = 0.0
        self.gas_readings: dict[str, dict] = {}
        """Per chain: the gas cost adopted, where it came from and when.
        ``source`` is ``chain`` for a fresh ``eth_gasPrice`` read, ``table``
        when the read failed and ``CHAIN_GAS_USD`` stands in."""
        self.gas_read_failures = 0
        self.max_book_fetches_per_tick = (
            max_book_fetches_per_tick
            if max_book_fetches_per_tick is not None
            else config.runtime.max_evaluations_per_tick
        )
        self._pool_by_address = {
            route.pool.pair_address.lower(): route.pool for route in routes
        }

    async def run(self, on_tick=None, checkpointer=None) -> SimulationResult:
        """Poll, screen, execute, repeat.

        A cycle that raises is logged and skipped rather than ending the run.
        Over twenty minutes an unhandled exception is a visible failure; over
        a day it is a certainty, and letting one transient malformed response
        destroy twenty-three hours of observation would be the worst possible
        trade-off. Consecutive failures are counted so a genuinely broken run
        still stops instead of spinning.
        """
        self.checkpointer = checkpointer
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
                try:
                    report = await self._tick(index)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - see docstring
                    self.failed_ticks += 1
                    self.consecutive_failures += 1
                    logger.warning(
                        "cycle %d failed (%d in a row): %s",
                        index,
                        self.consecutive_failures,
                        exc,
                        exc_info=self.consecutive_failures == 1,
                    )
                    if self.consecutive_failures >= self.max_consecutive_failures:
                        logger.error(
                            "%d cycles failed in a row; stopping",
                            self.consecutive_failures,
                        )
                        break
                    index += 1
                    await asyncio.sleep(min(interval, 5.0))
                    continue

                self.consecutive_failures = 0
                result.ticks.append(report)
                if checkpointer is not None:
                    checkpointer.record_tick(
                        report,
                        {
                            "confirmed_total": self.confirmed_count,
                            "unconfirmed_skips": self.unconfirmed_skips,
                            "failed_ticks": self.failed_ticks,
                        },
                    )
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

    async def _refresh_transfer_status(self, now: float) -> None:
        """Ask the exchange again whether each route's assets can move.

        Discovery checked once. KuCoin suspended COQ deposits and
        withdrawals on Avalanche during the 24-hour run, and the route kept
        trading inventory it could never rebalance. A suspended asset stops
        its route from opening new cycles; a re-enabled one lets it resume.
        """
        interval = self.config.rotation.transfer_status_refresh_seconds
        if interval <= 0 or now - self._transfer_status_checked_at < interval:
            return
        fetch = getattr(self.kucoin, "fetch_currencies", None)
        if fetch is None:
            return
        self._transfer_status_checked_at = now
        try:
            currencies = await fetch(use_cache=False)
        except Exception as exc:  # noqa: BLE001 - a failed refresh keeps the last answer
            logger.warning("transfer status refresh failed: %s", exc)
            return

        from ..discovery.routes import normalise_quote_symbol
        from ..discovery.universe import map_chain

        def lookup(symbol: str, chain_id: str):
            currency = currencies.get(symbol)
            if currency is None:
                return None
            for kucoin_chain, token in currency.tokens.items():
                if map_chain(kucoin_chain) == chain_id:
                    return token
            return None

        for route in self.routes.values():
            for attribute, symbol in (
                ("chain_token", route.token_symbol),
                ("quote_chain_token", normalise_quote_symbol(route.pool.quote_symbol)),
            ):
                current = getattr(route, attribute)
                fresh = lookup(symbol, route.pool.chain_id)
                if current is None or fresh is None:
                    continue
                if (fresh.withdrawal_enabled, fresh.deposit_enabled) != (
                    current.withdrawal_enabled, current.deposit_enabled
                ):
                    self.transfer_status_changes += 1
                    logger.warning(
                        "%s on %s: withdraw %s -> %s, deposit %s -> %s",
                        symbol, route.pool.chain_id,
                        current.withdrawal_enabled, fresh.withdrawal_enabled,
                        current.deposit_enabled, fresh.deposit_enabled,
                    )
                setattr(route, attribute, fresh)

    def _refresh_cex_fees(self, tickers: dict[str, dict]) -> None:
        """Adopt the fee the venue publishes this tick.

        The class coefficient rides in every ticker, so a reclassification
        or a fee promotion mid-run is priced from the cycle it happens rather
        than from the next discovery. Discovery set the same fields, so this
        is a no-op until something changes -- and a change is logged, since a
        route whose cost moved is a different route.
        """
        for route in self.routes.values():
            token_fees = fees_from_ticker(tickers.get(route.cex_symbol) or {})
            bridge_fees = (
                fees_from_ticker(tickers.get(route.bridge_symbol) or {})
                if route.bridge_symbol
                else None
            )
            before = (route.cex_taker_fee, route.bridge_taker_fee)
            if route.adopt_cex_fees(token_fees, bridge_fees):
                logger.info(
                    "%s: CEX taker fee %.2f -> %.2f bps (bridge %.2f -> %.2f)",
                    route.route_id,
                    before[0] * 10_000,
                    route.cex_taker_fee * 10_000,
                    before[1] * 10_000,
                    route.bridge_taker_fee * 10_000,
                )

    async def _refresh_gas(self, now: float, native_prices: dict[str, float]) -> None:
        """Price each chain's swap from its gas price, at start and on an interval.

        ``CHAIN_GAS_USD`` was a static table 5-26 times above a swap's cost
        on 2026-09-23, and gas sets both the break-even and the smallest
        economic trade (``economic_notional_floor``), so an assumed value
        here decides which trades exist. The cost is ``eth_gasPrice`` x
        ``gas.swap_gas_units`` x the native token's KuCoin mid, which the
        tick already fetched. A chain in ``fees.gas_overrides`` keeps the
        configured value.

        A chain whose read fails keeps its last good reading, labelled
        ``chain-stale`` with the time it was taken, for up to
        ``GAS_STALE_REFRESHES`` refreshes, re-priced at the current native
        price when there is one; only then, or with no reading at all, does
        it fall back to the table. Falling straight back threw away a
        measurement for an assumption: an Ethereum swap read at $1.20 went
        to the table's $0.05 for ten minutes on one failed call, 24 times
        cheaper, and the table is the flattering side whenever the chain
        runs above it.
        """
        settings = self.config.gas
        if not settings.read_from_chain or self.rpc is None:
            return
        read = getattr(self.rpc, "gas_price", None)
        if read is None:
            return
        if self._gas_checked_at > 0 and now - self._gas_checked_at < settings.refresh_seconds:
            return
        self._gas_checked_at = now

        overrides = {
            chain.lower() for chain in (self.config.fees.gas_overrides or {})
        }
        chains = sorted(
            {
                route.pool.chain_id.lower()
                for route in self.routes.values()
                if route.pool.chain_id.lower() not in overrides
                and self.rpc.supports(route.pool.chain_id)
            }
        )
        if not chains:
            return
        answers = await asyncio.gather(
            *(read(chain) for chain in chains), return_exceptions=True
        )
        for chain, answer in zip(chains, answers):
            native = native_prices.get(CHAIN_NATIVE_SYMBOL.get(chain, ""), 0.0)
            usd = 0.0
            if not isinstance(answer, BaseException) and native > 0:
                usd = gas_usd_from_price(answer, native, settings.swap_gas_units)
            if usd > 0:
                reading = {
                    "gas_usd": usd,
                    "gas_price_gwei": answer / 1e9,
                    "native_usd": native,
                    "source": "chain",
                    "at": now,
                }
            else:
                self.gas_read_failures += 1
                reading = self._stale_gas_reading(chain, now, native)
                logger.warning(
                    "%s gas read failed (%s); using %s",
                    chain,
                    answer if isinstance(answer, BaseException) else "no native price",
                    "the last reading" if reading else "the table",
                )
                if reading is None:
                    reading = {
                        "gas_usd": gas_for(chain),
                        "gas_price_gwei": None,
                        "native_usd": native or None,
                        "source": "table",
                        "at": now,
                    }
            self.gas_readings[chain] = reading
            for route_id, route in self.routes.items():
                if route.pool.chain_id.lower() != chain:
                    continue
                route.gas_usd = reading["gas_usd"]
                self.bots[route_id].gas_source = reading["source"]

    def _stale_gas_reading(self, chain: str, now: float, native: float) -> dict | None:
        """The last chain reading, if it is recent enough to stand in."""
        last = self.gas_readings.get(chain)
        if not last or last.get("source") not in ("chain", "chain-stale"):
            return None
        # Counted, not timed: refreshes land a little after each interval
        # (they run on ticks), so an age limit of N intervals let only N-1
        # failed refreshes through -- the third, at +1,801.5 s against a
        # 1,800 s limit, fell to the table. The age bound stays as a
        # backstop for a run that paused between refreshes.
        failures = int(last.get("failed_refreshes", 0)) + 1
        if failures > GAS_STALE_REFRESHES:
            return None
        refresh = max(self.config.gas.refresh_seconds, 1.0)
        if now - last.get("at", now) > (GAS_STALE_REFRESHES + 1) * refresh:
            return None
        gwei = last.get("gas_price_gwei")
        usd = last["gas_usd"]
        if gwei and native > 0:
            usd = gas_usd_from_price(gwei * 1e9, native, self.config.gas.swap_gas_units)
        return {
            "gas_usd": usd,
            "gas_price_gwei": gwei,
            "native_usd": native or last.get("native_usd"),
            "source": "chain-stale",
            "at": last.get("at", now),
            "failed_refreshes": failures,
        }

    async def _confirm_on_chain(
        self, route_ids: list[str], limit: int | None = None
    ) -> dict[str, "DexPool"]:
        """Re-price the flagged routes from the chain before anything trades.

        Returns a pool snapshot per route that could be confirmed.  A route
        absent from the result could not be read -- either its chain has no
        reader (every non-EVM venue, for now) or the call failed -- and the
        caller decides whether to trade it on feed pricing or skip it.

        Only the flagged handful are read, not the whole universe, which is
        what keeps this affordable: roughly twenty reads per cycle against
        the several hundred routes under simulation.
        """
        if self.rpc is None or not route_ids:
            return {}

        requests: list[tuple[str, str, str, str]] = []
        wanted: list[str] = []
        if limit is None:
            limit = self.config.rpc.max_confirmations_per_tick or self.max_book_fetches_per_tick
        for route_id in route_ids[:limit]:
            pool = self.routes[route_id].pool
            if not self.rpc.supports(pool.chain_id):
                self.unsupported_chain_routes.add(route_id)
                continue
            if not pool.base_address or not pool.quote_address:
                continue
            requests.append(
                (pool.chain_id, pool.pair_address, pool.base_address, pool.quote_address)
            )
            wanted.append(route_id)

        if not requests:
            return {}

        try:
            prices = await self.rpc.read_prices(requests)
        except Exception as exc:  # noqa: BLE001 - a failed read must not stop the cycle
            logger.warning("chain confirmation failed: %s", exc)
            return {}

        confirmed: dict[str, DexPool] = {}
        for route_id, (chain, address, _, _) in zip(wanted, requests):
            reading = prices.get(f"{chain}:{address.lower()}")
            if reading is None:
                # The chain is supported but this pool could not be read.
                # Uniswap V4's singleton design gives pools no individual
                # contract, and Curve exposes coins()/balances() rather than
                # token0()/getReserves(), so neither answers the probe.
                self.unreadable_pool_routes.add(route_id)
                continue
            pool = self.routes[route_id].pool
            try:
                repriced = pool.repriced(
                    price_native=reading.price_native,
                    reserve_base=reading.reserve_base,
                    reserve_quote=reading.reserve_quote,
                    observed_at=reading.observed_at,
                    fee_bps=reading.fee_bps,
                )
            except ValueError as exc:
                logger.debug("cannot reprice %s: %s", route_id, exc)
                continue

            if pool.price_native > 0:
                divergence = abs(reading.price_native / pool.price_native - 1.0)
                self.confirmation_divergences.append(divergence)
                if divergence > self.config.rpc.warn_divergence:
                    self.significant_divergences += 1
                    logger.debug(
                        "%s: feed %.8g vs chain %.8g (%.1f bps)",
                        route_id,
                        pool.price_native,
                        reading.price_native,
                        divergence * 10_000,
                    )
            self.confirmed_count += 1
            confirmed[route_id] = repriced
        return confirmed

    async def _tick(self, index: int) -> TickReport:
        started = time.monotonic()
        now = time.time()
        # Transfers are paid inside screening and settlement, so the
        # cycle's share is read off the bots' running totals.
        travel_before = self._travel_cost_usd()

        tickers, pools = await asyncio.gather(
            self.kucoin.fetch_tickers(),
            self.dexscreener.refresh_pools(
                [route.pool for route in self.routes.values()]
            ),
        )

        bridge_prices = _bridge_prices(tickers)
        self._refresh_cex_fees(tickers)
        await self._refresh_transfer_status(now)
        await self._refresh_gas(now, bridge_prices)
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
        if self._require_confirmation:
            # Routes already known to be unconfirmable can never book a
            # trade, but they keep showing an apparent edge (that is *why*
            # they were flagged) and so keep winning evaluation slots. In
            # the first widened run 33 of 48 slots per cycle went to 22 such
            # routes, starving the ones that could actually trade. Once a
            # route has failed to confirm, it stops competing for budget.
            blocked = self.unreadable_pool_routes | self.unsupported_chain_routes
            if blocked:
                signals = [item for item in signals if item[1] not in blocked]
        selected = signals[: self.max_book_fetches_per_tick]
        selected_ids = [route_id for _, route_id, _ in selected]

        # A route whose gap was open on a chain-confirmed price last cycle
        # is read again this cycle whether or not the screen flags it now.
        # Otherwise the drift model only ever sees gaps that stayed open
        # long enough to be flagged twice -- the sample in which closing
        # looks rare -- and a coin flip stands in for what gaps do next.
        followups = [
            route_id
            for route_id in sorted(self._observe_next)
            if route_id not in set(selected_ids)
        ][: self.max_followups_per_tick]

        # Tier 2 sharpens *both* venues, not just the exchange. Fetching deep
        # order books while still trusting a feed price that runs ~30s behind
        # would refine the side that was already accurate and execute on the
        # side that was not.
        symbols: set[str] = set()
        for _, route_id, _ in selected:
            symbols.update(self.routes[route_id].cex_symbols)
        books, confirmations = await asyncio.gather(
            self.kucoin.fetch_orderbooks(
                sorted(symbols), self.config.runtime.orderbook_depth
            ),
            self._confirm_on_chain(
                selected_ids + followups,
                limit=(
                    self.config.rpc.max_confirmations_per_tick
                    or self.max_book_fetches_per_tick
                )
                + len(followups),
            ),
        )

        for route_id in followups:
            snapshot = confirmations.get(route_id)
            if snapshot is None:
                continue
            self.followup_confirmations += 1
            self.routes[route_id].pool = snapshot
            self.bots[route_id].observe_chain(now, snapshot.to_pool())

        trades = 0
        evaluated: list[str] = []
        profit = 0.0
        for _, route_id, bridge_price in selected:
            route = self.routes[route_id]
            token_book = books.get(route.cex_symbol)
            if token_book is None:
                continue
            bridge_book = (
                books.get(route.bridge_symbol) if route.bridge_symbol else None
            )

            pool_snapshot = confirmations.get(route_id)
            if pool_snapshot is None:
                if self._require_confirmation:
                    self.unconfirmed_skips += 1
                    continue
            else:
                # Adopt the confirmed snapshot as the route's state, not just
                # as an argument. The bot's guards cross-check the price it is
                # given against ``route.pool``; leaving that on the feed value
                # would make a large feed-versus-chain disagreement look like
                # corruption and veto the trade -- precisely inverting the
                # point of confirming. The next tier-1 refresh overwrites it.
                route.pool = pool_snapshot

            records = self.bots[route_id].evaluate(
                pool=route.pool.to_pool(),
                token_book=token_book,
                bridge_book=bridge_book,
                bridge_price_usd=bridge_price,
                now=now,
                price_source="chain" if route.pool.is_chain_priced else "feed",
            )
            evaluated.append(route_id)
            if records and self.checkpointer is not None:
                self.checkpointer.record_trades(records)
            trades += len(records)
            profit += sum(record.profit_usd for record in records)

        # Scheduled from what evaluation found on the chain, not from the
        # screen: the trade condition is the conditioning event, and only
        # evaluation tests it (``RouteBot._note_trade_condition``).
        self._observe_next = {
            route_id for route_id in evaluated if self.bots[route_id].gap_open
        }

        return TickReport(
            index=index,
            timestamp=now,
            duration_seconds=time.monotonic() - started,
            routes_screened=len(self.bots),
            routes_evaluated=len(selected),
            trades=trades,
            trade_profit_usd=profit,
            pools_refreshed=len(pools),
            books_fetched=len(books),
            chain_confirmed=len(confirmations),
            transfer_cost_usd=self._travel_cost_usd() - travel_before,
            running_net_usd=sum(bot.realised_profit_usd for bot in self.bots.values()),
        )

    def _travel_cost_usd(self) -> float:
        return sum(bot.stats.travel_cost_usd for bot in self.bots.values())


def _preserve_orientation(current, refreshed):
    """Fold refreshed reserves into a pool without losing its orientation.

    A refreshed record comes back in the feed's own base/quote order, which
    may be the reverse of how the route uses it.  Re-orienting by address
    keeps the route's base token fixed; if the refresh cannot be matched the
    previous snapshot is retained rather than silently flipping the pair.

    A declared fee is carried across for the same reason orientation is: the
    feed cannot know it, so every refreshed record arrives with the venue's
    table guess.  Dropping the chain's answer would mean the fee shown -- and
    the break-even computed from it -- depended on whether a refresh or a
    confirmation happened last in the cycle.  TUT was confirmed 91 times out
    of 166 and still reported 25 bps against a real tier of 100.
    """
    from dataclasses import replace

    from ..discovery.pools import orient_to_token

    oriented = orient_to_token(refreshed, current.base_address)
    if oriented is None:
        return current
    if current.fee_source == "declared":
        oriented = replace(
            oriented, fee=current.fee, fee_source="declared"
        )
    return oriented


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
