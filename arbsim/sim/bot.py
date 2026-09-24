"""Per-route arbitrage bot: the state machine of Fig. 2.

One instance runs the paper's six-step loop for a single route::

    1 set volume      -> Eq. (22)-(25)
    2 set price       -> Eq. (26)-(29), then place the limit orders
    3 monitor markets -> 3a fill test, 3b CEX drift, 3c DEX drift
    4 cancel orders   -> requote when 3b or 3c trips
    5 execute trades  -> 5a DEX swap, 5b CEX market order
    6 restart

Fill detection deserves its statement of assumptions, since it is where a
simulation can most easily flatter itself.  A resting bid is treated as
filled only when the visible book actually crosses it -- the best ask has
come down to or below the bid price -- and only for the notional resting at
crossing prices.  That reproduces partial fills, which the paper calls out
as the common case (step 4).  What it cannot reproduce is queue position:
between two snapshots other makers may have been filled first.  The
simulation therefore assumes the bot is at the front of the queue at its
price, which is optimistic; it is offset by pricing every leg against the
*visible* book only, which is pessimistic where hidden orders exist.
"""

from __future__ import annotations

import logging
import time
import zlib
from collections import deque
from dataclasses import dataclass, field

from ..config import Config
from ..core.amm import Pool, Side, apply_swap, spot_price
from ..core.costs import CostLedger
from ..core.stats import ReservoirSample
from .bookmemory import BookMemory
from .drift import ExecutionDrift, latency_for
from ..core.models import Direction, Route, Strategy
from ..core.orderbook import OrderBook
from ..core.profit import RoundTrip
from .execution import MarketView, execute_maker_cycle, execute_taker_cycle
from .portfolio import (
    Inventory,
    assess_inventory,
    compute_quote_sizes,
    initial_inventory,
    rotate,
)
from .quoting import (
    Quote,
    breakeven_spread_bps,
    build_quote,
    cex_depth_caps_usd,
    choose_spread_bps,
    deviation_bps,
    dex_depth_cap_usd,
    quote_is_marketable,
    reference_price_usd,
)

logger = logging.getLogger(__name__)

OUTCOME_TOLERANCE_BPS = 0.01
"""Float slack when a trade's implied gap is compared with the widest one
seen, and nothing more.

A trade taken exactly at its route's widest gap implies that gap to within
about 1e-4 bps once both are on one basis (a buy on the exchange 250 bps
under the pool: 256.41032 implied against 256.41026).  The 5 bps first
used here was never measured and every case cited for it passed on the
basis conversion alone (POP: 262.8 implied against 262.94)."""

IMPACT_FORGET_HALF_LIVES = 10.0
"""A pending swap is dropped once it has decayed this many half-lives
(0.1% of its size left); before that it is only scaled down."""


def _screen_gap_in_trade_basis(gap_bps: float, direction: Direction | None) -> float:
    """A screened gap restated on the basis a trade of ``direction`` implies.

    The screen divides every gap by the pool price; a buy-on-exchange cycle
    spends its notional at the exchange ask, so its implied gap is divided
    by the ask: ``g' = g / (1 - g)``.  The sell-on-exchange side is already
    on the pool's basis.
    """
    if direction is not Direction.BUY_CEX_SELL_DEX:
        return gap_bps
    fraction = gap_bps / 10_000.0
    if fraction >= 1.0:
        return float("inf")
    return fraction / (1.0 - fraction) * 10_000.0


@dataclass
class TradeRecord:
    """One completed simulated cycle."""

    route_id: str
    token: str
    strategy: str
    style: str
    side: str
    timestamp: float
    notional_usd: float
    profit_usd: float
    realised_spread_bps: float
    spread_bps: float
    dex_drift_bps: float
    cex_drift_bps: float
    aborted_reason: str
    costs: dict
    legs: list
    price_source: str = "feed"
    """``chain`` when the DEX price was confirmed on chain before booking."""
    counterfactual: dict = field(default_factory=dict)
    """What this trade would have booked under the assumptions the audit
    removed, so one run reports what each one was worth. See
    :meth:`RouteBot._counterfactual`."""
    gas_source: str = "table"
    """Where the gas this cycle paid came from: ``chain`` (read from
    ``eth_gasPrice`` this run), ``table`` (``CHAIN_GAS_USD``, the fallback)
    or ``config`` (``fees.gas_overrides``)."""

    def as_dict(self) -> dict:
        return {
            "route_id": self.route_id,
            "token": self.token,
            "strategy": self.strategy,
            "style": self.style,
            "side": self.side,
            "timestamp": round(self.timestamp, 3),
            "notional_usd": round(self.notional_usd, 2),
            "profit_usd": round(self.profit_usd, 6),
            "realised_spread_bps": round(self.realised_spread_bps, 3),
            "configured_spread_bps": round(self.spread_bps, 3),
            "dex_drift_bps": round(self.dex_drift_bps, 3),
            "cex_drift_bps": round(self.cex_drift_bps, 3),
            "price_source": self.price_source,
            "gas_source": self.gas_source,
            "aborted_reason": self.aborted_reason,
            "costs": self.costs,
            "flat_fee_profit_usd": self.counterfactual.get("flat_fee_profit_usd", self.profit_usd),
            "own_impact_bps": self.counterfactual.get("own_impact_bps", 0.0),
            "drift_usd": self.counterfactual.get("drift_usd", 0.0),
            "drift_capped_usd": self.counterfactual.get("drift_capped_usd", 0.0),
            "counterfactual": self.counterfactual,
            # The legs are the audit trail: which venue paid what, and how
            # far the pool drifted in flight. Dropping them from the file
            # left the ZAMA question unanswerable from the record.
            "legs": self.legs,
        }


@dataclass
class RouteSignal:
    """What a cheap top-of-book pass concluded about a route this tick."""

    route_id: str
    needs_execution: bool
    reason: str = ""
    edge_bps: float = 0.0


@dataclass
class BotStats:
    """Accumulated behaviour of one route's bot over a run."""

    ticks: int = 0
    quotes_placed: int = 0
    requotes: int = 0
    fills: int = 0
    taker_executions: int = 0
    aborted_cycles: int = 0
    rotations: int = 0
    best_edge_bps: float = 0.0
    rejected_reference_mismatch: int = 0
    """Cycles where the rebuilt price disagreed with the feed's own."""
    rejected_implausible_edge: int = 0
    """Cycles showing a gap too large to be a real, capturable opportunity."""
    rejected_stale_repeat: int = 0
    """Cycles skipped because the reference price had not moved since a trade."""
    rejected_stale_pool: int = 0
    """Cycles skipped because the pool snapshot was too old to trust."""
    chain_confirmed_cycles: int = 0
    """Evaluations that ran on a chain-confirmed price rather than the feed."""
    declined_below_floor: int = 0
    """Profitable cycles too small to be worth sending (``min_profit_usd``)."""
    sent_below_floor: int = 0
    """Cycles sent at or above the floor that landed below it once the pool
    moved in flight. Booked whatever they made, losses included."""
    declined_participation: int = 0
    """Cycles skipped because the route had used up its share of the flow."""
    trimmed_to_participation: int = 0
    """Trades sized down to the flow the venues actually support."""
    declined_no_inventory: int = 0
    """Gaps in a direction the route's balances could no longer fund."""
    declined_shallow_pool: int = 0
    """Cycles refused because the pool's measured depth is below the floor."""
    trimmed_to_depth: int = 0
    """Trades sized down to the largest size the router was seen to honour."""
    drifted_trades: int = 0
    """Trades displaced by the pool moving while the transaction flew."""
    undrifted_trades: int = 0
    """Trades with too little chain history to displace: a gap, not a pass."""
    drift_cost_usd: float = 0.0
    """Profit given back to adverse moves in flight."""
    drift_gain_usd: float = 0.0
    """Profit received from favourable ones (a gap that kept widening)."""
    drift_gain_capped: int = 0
    """Favourable draws cut back to the widest gap the route has shown."""
    drift_gain_capped_usd: float = 0.0
    """How much of the favourable drift the cap removed."""
    declined_unproven_edge: int = 0
    """Cycles where no quote was rested because the market never showed a gap."""
    declined_uneconomic_size: int = 0
    """Trades refused because fixed gas would have dominated the notional."""
    rejected_turnover: int = 0
    """Cycles skipped because the pool became too contested to be our kind."""
    rejected_implausible_outcome: int = 0
    """Cycles whose realised spread was too large to be real, so not booked."""
    declined_unprofitable_taker: int = 0
    """Taker cycles that priced out negative and were therefore not sent."""
    declined_no_own_followup: int = 0
    """Chain-priced taker cycles that would have been sent but were held
    back because the route had no open-gap follow-up of its own to price
    their drift from (``execution.require_own_followup``)."""
    no_gap_cycles: int = 0
    """Taker-only screens and evaluations with nothing to take: the gap was
    below the screening threshold or nothing crossed at a price that pays.
    Counted apart from ``declined_unproven_edge``, which is the maker gate."""
    declined_book_unchanged: int = 0
    """Cycles refused because the book was the one our last fill came from."""
    declined_book_consumed: int = 0
    """Cycles marketable on the venue's snapshot but not once our own
    earlier fills were removed from it: the old model would have traded."""
    book_trim_usd: float = 0.0
    """Crossing depth not traded because our own earlier fills had taken it."""
    impacted_trades: int = 0
    """Booked trades priced against a pool still carrying our own earlier
    swap: counted when the trade settles, from its "own impact" leg."""
    impacted_cycles: int = 0
    """Cycles priced against such a pool, whether or not they were then
    sent. Counted apart because a cycle our impact pushed under the floor
    is the mechanism working, not a trade (POP on the final recording:
    26 trades, 7 of them impacted, 11 cycles priced so)."""
    own_impact_reconciled: int = 0
    """Times our pending swaps were dropped because the observed price had
    moved past where they would have left it."""
    own_impact_expired: int = 0
    """Pending swaps dropped after decaying for ``IMPACT_FORGET_HALF_LIVES``
    half-lives."""
    followup_observations: int = 0
    """Chain reads taken because the gap was open on the previous cycle."""
    rotations_refused: int = 0
    """Transfers a low bucket asked for that could not be made."""
    rotations_unearned: int = 0
    """Transfers not made because the route had not yet netted their cost."""
    travel_cost_usd: float = 0.0
    """Withdrawal fees and transfer gas paid to move inventory, net of profit."""
    declined_transfers_suspended: int = 0
    """Cycles refused because the exchange had stopped moving the asset."""


class RouteBot:
    """Runs the Fig. 2 loop for one route against live market snapshots."""

    def __init__(
        self,
        route: Route,
        config: Config,
        book_memories: dict[str, BookMemory] | None = None,
        drift_pool: deque | None = None,
    ) -> None:
        """``book_memories`` and ``drift_pool`` are shared by the engine
        across every route: one memory per exchange symbol, so two routes
        on the same market cannot both eat one resting order, and one pool
        of conditional drift samples for routes short of their own. A bot
        built alone gets private ones."""
        self.route = route
        self.config = config
        self.inventory: Inventory = initial_inventory(route, config)
        self.ledger = CostLedger()
        self.quote: Quote | None = None
        self.quote_reference_price: float = 0.0
        self.quote_bridge_price: float = 0.0
        self.last_book: OrderBook | None = None
        self.trades: list[TradeRecord] = []
        self.stats = BotStats()
        self.realised_profit_usd: float = 0.0
        self.started_at: float = time.time()
        self.spread_samples = ReservoirSample(
            capacity=config.runtime.max_edge_samples
        )
        self.last_trade_reference: float = 0.0
        self.price_source: str = "feed"
        self.traded_notional_usd: float = 0.0
        self.drift = ExecutionDrift(
            latency_seconds=config.execution.latency_seconds.get(
                route.pool.chain_id, latency_for(route.pool.chain_id)
            ),
            # Per route, so one route's trade sequence does not shift every
            # other route's draws and make runs incomparable. crc32 rather
            # than hash(): Python randomises string hashing per process, so
            # a "seeded" model built on it would reproduce nothing.
            seed=config.execution.drift_seed ^ zlib.crc32(route.route_id.encode()),
            pooled=drift_pool,
            owner=route.route_id,
        )
        self._participation_budget_usd: float = 0.0
        self._participation_accrued_at: float = 0.0
        self._book_memories: dict[str, BookMemory] = (
            book_memories if book_memories is not None else {}
        )
        self._pending_swaps: list[tuple] = []
        """``(side, amount, placed_at)`` of our swaps still in the pool."""
        self._impact_anchor: tuple[float, float] | None = None
        """``(spot before, spot after)`` our pending swaps would leave the pool at."""
        self._impact_anchor_pool: Pool | None = None
        """The observed pool the anchor was taken from, to re-apply the
        decayed swaps to when reconciling."""
        self.gap_open: bool = False
        """Whether the last chain-confirmed evaluation met the trade condition:
        the candidate quote was marketable and the repeat guard passed."""
        self.gap_direction: int = 0
        """Which way the pool would move to close it: +1 up, -1 down."""
        self.screen_direction: int = 0
        """Which side the last screened edge favoured: +1 when the exchange
        bid led (a sell at the exchange, walking the bids), -1 when the ask
        did. Kept apart from ``gap_direction``, which belongs to the drift
        model and is reset by every evaluation that does not meet the trade
        condition; the report sizes an untraded route by the side it would
        walk, and read from ``gap_direction`` that was nearly always zero,
        so it fell back to the deeper side ($300 where the bids held
        $20.30)."""
        self.gas_source: str = (
            "config"
            if route.pool.chain_id.lower() in (config.fees.gas_overrides or {})
            else "table"
        )
        """Where ``route.gas_usd`` came from; the engine sets ``chain`` once
        it has read the chain's gas price."""
        self._low_since: dict[str, float] = {}
        """When each inventory bucket was first seen below its low mark."""

    def memory_for(self, symbol: str) -> BookMemory:
        """The book memory of one exchange market, shared with every route
        the engine runs on it."""
        memory = self._book_memories.get(symbol)
        if memory is None:
            memory = BookMemory(
                ttl_seconds=self.config.execution.book_memory_seconds,
                relocation_seconds=self.config.execution.book_memory_relocation_seconds,
            )
            self._book_memories[symbol] = memory
        return memory

    @property
    def book_memories(self) -> dict[str, BookMemory]:
        """Every market memory this route can see, by symbol: the engine's
        shared dict, or the bot's own when it was built alone."""
        return self._book_memories

    @property
    def book_memory(self) -> BookMemory:
        """The memory of this route's token market."""
        return self.memory_for(self.route.cex_symbol)

    @book_memory.setter
    def book_memory(self, memory: BookMemory) -> None:
        self._book_memories[self.route.cex_symbol] = memory

    # -- data-quality guards ------------------------------------------------

    def _pool_is_fresh(self, now: float) -> bool:
        """Reject a pool snapshot too old to still describe the live price."""
        age = now - self.route.pool.fetched_at
        if age > self.config.strategy.max_pool_age_seconds:
            self.stats.rejected_stale_pool += 1
            logger.debug(
                "%s: pool snapshot is %.0fs old", self.route.route_id, age
            )
            return False
        return True

    def _reference_is_trustworthy(self, reference: float) -> bool:
        """Cross-check the rebuilt reference against the feed's own USD price.

        ``reference`` is reconstructed as the pool's spot price converted to
        USD through the bridge market.  The feed publishes its own USD price
        for the same token, arrived at independently.  Agreement is the
        invariant the whole model rests on; disagreement means the pool
        snapshot, the bridge quote, or the pair orientation is wrong, and the
        difference would otherwise be read as free money.
        """
        feed_price = self.route.pool.price_usd
        if feed_price <= 0 or reference <= 0:
            return False
        divergence = abs(reference / feed_price - 1.0)
        if divergence > self.config.strategy.max_reference_divergence:
            self.stats.rejected_reference_mismatch += 1
            logger.debug(
                "%s: rebuilt price %.8g disagrees with feed %.8g (%.2f%%)",
                self.route.route_id,
                reference,
                feed_price,
                divergence * 100.0,
            )
            return False
        return True

    def _pool_is_still_eligible(self, pool_snapshot) -> bool:
        """Re-check the discovery filter that can change while we trade.

        Turnover is the one selection criterion that moves. TVL and volume
        are both live figures, so a pool inside the ceiling at discovery can
        drift outside it hours later -- AIN ran to 35.8 against a limit of
        25 and booked $496.69, 78% of a run, at realised spreads up to 2,474
        bps on synthetic depth. High turnover means aggregator-routed flow,
        which is exactly the population the ceiling exists to exclude, and a
        stale snapshot of it is not a reason to keep trading.
        """
        ceiling = self.config.filters.max_pool_turnover
        if ceiling <= 0:
            return True
        turnover = getattr(pool_snapshot, "turnover", 0.0)
        if turnover > ceiling:
            self.stats.rejected_turnover += 1
            return False
        return True

    def _apply_execution_drift(self, trip, direction: Direction | None = None) -> None:
        """Displace the settled cycle by how far the pool moves in flight.

        Applied to ``usd_in`` -- the proceeds of the leg that executes on
        chain -- because that is what a moved pool actually changes. The
        cost side is untouched: gas is paid regardless, which is precisely
        why an adverse move can turn a thin win into a loss rather than
        merely a smaller win.

        A route with no chain history at all, and a run with no follow-ups
        on any route, drifts zero and trades as it always did. That is a
        gap, not a safe default, so it is counted.
        """
        if not self.config.execution.model_drift:
            return
        if not self.drift.can_draw:
            self.stats.undrifted_trades += 1
            return
        displacement_bps = self.drift.draw_bps()
        if displacement_bps == 0.0:
            return
        adjustment = trip.notional_usd * displacement_bps / 10_000.0
        capped_usd = 0.0
        if adjustment > 0:
            # A favourable move can make the booked gap wider than any the
            # route has ever shown, which the believability check cannot
            # see because it runs on the decided trade. ZAMA's four
            # drifted trades in the 16.8-hour run all drew favourably and
            # one booked 273.6 bps against an observed maximum of 254. The
            # venue could not have paid more than the widest gap seen, so
            # the gain is cut there; an adverse move stays whole.
            ceiling = self._favourable_drift_ceiling_usd(trip, direction)
            if adjustment > ceiling:
                capped_usd = adjustment - ceiling
                adjustment = ceiling
                displacement_bps = (
                    adjustment / trip.notional_usd * 10_000.0
                    if trip.notional_usd > 0
                    else 0.0
                )
                self.stats.drift_gain_capped += 1
                self.stats.drift_gain_capped_usd += capped_usd
        trip.usd_in += adjustment
        trip.legs.append(
            {
                "leg": "execution drift",
                "bps": round(displacement_bps, 2),
                "usd": round(adjustment, 6),
                "capped_usd": round(capped_usd, 6),
                "latency_s": self.drift.latency_seconds,
            }
        )
        self.stats.drifted_trades += 1
        if adjustment < 0:
            self.stats.drift_cost_usd += -adjustment
        else:
            self.stats.drift_gain_usd += adjustment

    def _favourable_drift_ceiling_usd(self, trip, direction: Direction | None = None) -> float:
        """The most a favourable move may add before the gap it implies
        exceeds the widest one this route has observed.

        The same bound ``_outcome_is_believable`` applies to the decided
        trade, solved for the drift term, on the same price basis but
        without its tolerance: with fewer than ``min_edge_samples`` on
        record the absolute ceiling is all there is.
        """
        strategy = self.config.strategy
        if trip.notional_usd <= 0:
            return 0.0
        if self.spread_samples.count < strategy.min_edge_samples or (
            self.spread_samples.maximum <= 0
        ):
            widest = strategy.max_tradeable_edge_bps
        else:
            widest = min(
                strategy.max_tradeable_edge_bps,
                _screen_gap_in_trade_basis(
                    self.spread_samples.maximum * strategy.max_outcome_multiple,
                    direction,
                ),
            )
        cost_bps = trip.ledger.total_usd / trip.notional_usd * 10_000.0
        allowed_profit = trip.notional_usd * (widest - cost_bps) / 10_000.0
        return max(0.0, allowed_profit - trip.profit_usd)

    def _outcome_is_believable(self, trip, direction: Direction | None = None) -> bool:
        """Refuse a win implying a gap wider than any this route has shown.

        A trade captures a gross gap and pays costs out of it, so the gap it
        implies is ``realised + costs``. That gap either existed or it did
        not, and the route's own edge samples are the record of what existed
        -- one per cycle, taken during screening, for the whole run.

        The global ceiling this replaces could not see that. BR realised
        503.6 bps and paid 115.5, implying a 619 bps gap on a route whose
        observations topped out at 250. It passed because 503.6 is under
        1,000. One trade, 52% of a two-hour run. ANYONE implied 394 where
        366 was the widest ever seen.

        The mechanism is that screening measures the gap on the feed price
        while execution prices on the chain-confirmed one, so a sharp
        divergence between them manufactures a gap at execution that
        screening never recorded. The chain is the better price and the
        trade is correctly *priced*; what is unevidenced is that the
        opportunity was ever there.

        Costs are taken from the ledger rather than re-modelled, so the
        implied gap is what the cycle actually paid, not what it expected.

        Both sides of the comparison are put on one price basis first. The
        screen records a buy-on-exchange gap as ``1 - ask/pool``; the trade
        implies ``pool/ask - 1``, larger by about ``g**2`` for a gap ``g``,
        so a buy-on-exchange trade at its route's widest gap was refused as
        implausible while the same gap on the sell side was booked (ask 250
        bps under the pool: screen 250.0, implied 256.4).  The conversion
        alone accounts for every case the audit found (POP's 262.8 against
        a converted 262.94), so only float slack is added on top
        (``OUTCOME_TOLERANCE_BPS``): the 5 bps used at first widened a guard
        against unevidenced wins by an unmeasured amount on both sides,
        including the sell side, which never had a basis gap.
        """
        strategy = self.config.strategy
        realised = trip.realised_spread_bps
        if realised > strategy.max_tradeable_edge_bps:
            return False
        if self.spread_samples.count < strategy.min_edge_samples:
            # No history to contradict; the absolute ceiling is all we have.
            return True
        observed_max = self.spread_samples.maximum
        if observed_max <= 0 or trip.notional_usd <= 0:
            return True

        cost_bps = trip.ledger.total_usd / trip.notional_usd * 10_000.0
        implied_gross = realised + cost_bps
        ceiling = _screen_gap_in_trade_basis(
            observed_max * strategy.max_outcome_multiple, direction
        )
        return implied_gross <= ceiling + OUTCOME_TOLERANCE_BPS

    def _edge_is_plausible(self, edge_bps: float) -> bool:
        """Reject gaps too large to be a real, capturable opportunity."""
        if edge_bps > self.config.strategy.max_tradeable_edge_bps:
            self.stats.rejected_implausible_edge += 1
            logger.debug(
                "%s: implausible edge %.0f bps treated as bad data",
                self.route.route_id,
                edge_bps,
            )
            return False
        return True

    def _edge_has_been_demonstrated(self, pool: Pool, reference: float) -> bool:
        """Has this market ever actually produced a gap that clears its cost?

        The existing placement check validates the *quote*: its spread sits
        outside break-even.  That is necessary and it is not sufficient.  A
        quote can clear its own cost and still be unfillable at a profit,
        because the spread says nothing about whether gaps that wide occur
        here at all.

        On AKE we quoted 81.6 bps into a market whose 90th-percentile gap was
        29.7 bps.  A resting order 52 bps beyond anything the market
        organically produces can only be filled by the price running through
        it -- and a price running through a resting order is moving against
        it.  The fill is therefore adversely selected with probability near
        one, which is why the win rate over 55 such trades was exactly 0.0%
        rather than merely poor.  Across every negative-headroom route the
        day-one run lost $286.63 on 167 fills at a 1.8% win rate.

        So this asks the other question: in the samples gathered so far, has
        the 90th percentile of observed edge reached break-even?  Until a
        route has ``min_edge_samples`` observations it is treated as unproven
        and no quote is rested.  Blocking during warmup rather than allowing
        is deliberate -- permissive-until-proven-guilty is precisely what the
        run paid for.
        """
        from ..core.amm import Side, slippage_exact

        strategy = self.config.strategy
        if not strategy.require_demonstrated_edge:
            return True
        if self.spread_samples.count < strategy.min_edge_samples:
            return False

        notional = self.config.capital.resolved_max_trade_usd()
        token_quantity = notional / reference if reference > 0 else 0.0
        dex_slippage = (
            slippage_exact(pool, token_quantity, Side.SELL_BASE)
            if token_quantity > 0
            else 0.0
        )
        cex_slippage = 0.0
        if self.route.strategy is Strategy.TRIANGULAR and self.last_book is not None:
            if token_quantity > 0:
                probe = self.last_book.sell_base(token_quantity)
                if not probe.is_empty:
                    cex_slippage = abs(probe.slippage)
        breakeven = breakeven_spread_bps(
            self.route, self.config, notional, dex_slippage, cex_slippage,
            style="maker",
        )
        # Implausible readings are excluded here exactly as they are excluded
        # from trading, so a bad snapshot cannot certify a route it was never
        # allowed to trade.
        ceiling = strategy.max_tradeable_edge_bps
        usable = [edge for edge in self.spread_samples if edge <= ceiling]
        if not usable:
            return False
        ordered = sorted(usable)
        position = 0.90 * (len(ordered) - 1)
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        weight = position - lower
        p90 = ordered[lower] * (1.0 - weight) + ordered[upper] * weight
        return p90 >= breakeven

    def participation_budget_usd(self, now: float) -> float:
        """Notional this route may still trade without dominating the market.

        A dislocation can be real and still not be repeatable.  The flow the
        venues actually supply is the limit, so budget accrues with elapsed
        time against the slower of the CEX market and the DEX pool -- either
        can bind, and using the faster one would overstate capacity.

        Returns infinity when neither venue reports volume, since refusing
        to trade on missing data would be a silent, unexplained halt.
        """
        rate = self.config.capital.max_participation_rate
        if rate <= 0:
            return float("inf")
        cex_volume = self.route.cex_volume_24h_usd
        pool_volume = self.route.pool.volume_24h_usd
        volumes = [value for value in (cex_volume, pool_volume) if value > 0]
        if not volumes:
            return float("inf")

        # Accrue the budget incrementally rather than recomputing it from
        # the latest volume figure times total elapsed time.  The rolling
        # 24h volume moves during a long run, and recomputing meant a route
        # whose volume was high early kept a budget it had already spent
        # against a market that had since thinned: GIGGLE reached 53.6% of
        # its pool's flow against a 10% target, having been granted the
        # headroom hours earlier.  Accrual cannot be revoked retroactively,
        # so a decaying market simply stops earning new budget.
        now = max(now, self.started_at)
        warmup = self.config.capital.participation_warmup_seconds
        if self._participation_accrued_at <= 0.0:
            # The warmup is a floor on credited flow, not an addition to it:
            # a fresh route is granted that much so its first cycles can
            # trade, and accrual then continues from the end of that window.
            self._participation_accrued_at = self.started_at + warmup
            self._participation_budget_usd = (
                min(volumes) * warmup / 86_400.0 * rate
            )
        window = max(0.0, now - self._participation_accrued_at)
        if window > 0:
            self._participation_budget_usd += (
                min(volumes) * window / 86_400.0 * rate
            )
            self._participation_accrued_at = now
        return max(0.0, self._participation_budget_usd - self.traded_notional_usd)

    def economic_notional_floor(self) -> float:
        """Smallest trade on which this route's fixed gas is still bearable.

        Gas is a fixed cost, so whether a route is economic depends entirely
        on the size actually traded -- and the size actually traded is not
        the size the route was screened at.  Break-even is computed at the
        nominal max trade ($300), where BSC's $0.15 is 5 bps and Ethereum's
        $2.50 is 83 bps.  Participation and depth caps then cut the real
        trade to $10-$25, where that same gas is 90-2,500 bps, and nothing
        re-checked it.

        The thirty-minute run is unambiguous on this. Gross of gas it made
        +$4.05; it paid $10.82 of gas and finished at -$6.77. Its three
        winning trades were its three largest ($84.67, $40.55, $28.11, gas
        7-37 bps) and every loser was small. ANYONE traded $10.01 against
        $2.50 of gas -- 2,498 bps -- and lost $2.29 on a route whose
        reported capacity was $0.68.

        This is the same defect as the ungated quote: a check performed
        against the nominal quantity and never re-checked against the real
        one.  ``max_gas_fraction_of_trade`` already expresses the rule at
        discovery; this applies it where the size is finally known.
        """
        fraction = self.config.filters.max_gas_fraction_of_trade
        floor = self.config.capital.min_trade_usd
        if fraction > 0 and self.route.gas_usd > 0:
            floor = max(floor, self.route.gas_usd / fraction)
        return floor

    def _cap_to_measured_depth(self, notional: float) -> float:
        """Trim a trade to the size the pool was measured to honour.

        A concentrated pool's reported liquidity is a total, not a depth,
        and three of fifty-seven audited pools paid far less than the model
        predicted as size grew -- SUSHI by 4,128 bps at $1,000. Above the
        measured ceiling the model's output is not what the router gives,
        so trading there books a win the venue would not have paid.
        """
        ceiling = self.route.max_notional_usd
        if ceiling is None:
            return notional  # never audited; size as before
        if notional <= ceiling:
            return notional
        if ceiling < self.economic_notional_floor():
            self.stats.declined_shallow_pool += 1
            return 0.0
        self.stats.trimmed_to_depth += 1
        return ceiling

    def _cap_to_participation(self, notional: float, now: float) -> float:
        """Trim a trade to the participation budget, or drop it if too small.

        Trimming rather than refusing is what a real operator would do: take
        the size the market supports instead of standing aside entirely.
        """
        notional = self._cap_to_measured_depth(notional)
        if notional <= 0.0:
            return 0.0
        budget = self.participation_budget_usd(now)
        if notional <= budget:
            return notional
        if budget < self.economic_notional_floor():
            self.stats.declined_participation += 1
            return 0.0
        self.stats.trimmed_to_participation += 1
        return budget

    def _reference_has_moved(self, reference: float) -> bool:
        """True when the pool has re-priced since this route last traded.

        A real trade moves the pool it executes against, so the identical gap
        cannot be captured again at the identical price. Requiring the feed
        to show movement first stops a lagging snapshot from being banked
        once per cycle.
        """
        if not self.config.strategy.require_reference_move:
            return True
        if self.last_trade_reference <= 0:
            return True
        moved = abs(deviation_bps(self.last_trade_reference, reference))
        if moved < self.config.strategy.deviation_threshold_bps:
            self.stats.rejected_stale_repeat += 1
            return False
        return True

    # -- cheap pass ---------------------------------------------------------

    def screen(
        self,
        pool: Pool,
        top_bid: float,
        top_ask: float,
        bridge_price_usd: float,
        now: float,
    ) -> RouteSignal:
        """Decide from top-of-book alone whether this tick needs a deep look.

        Full depth is only fetched for routes that might actually trade,
        which keeps a tick's request budget bounded no matter how many routes
        are under simulation.
        """
        self.stats.ticks += 1
        self.gap_open = False
        if top_bid <= 0 or top_ask <= 0 or top_ask <= top_bid:
            return RouteSignal(self.route.route_id, False, "no top of book")

        reference = reference_price_usd(self.route, pool, bridge_price_usd)
        if reference <= 0:
            return RouteSignal(self.route.route_id, False, "no dex price")
        # Land whatever transfer has arrived and start the ones a low bucket
        # needs, every cycle: a transfer takes minutes, so it has to be
        # requested before the bucket is empty, not when a trade fails.
        self._rebalance(now, reference, bridge_price_usd)
        if not self._pool_is_fresh(now):
            return RouteSignal(self.route.route_id, False, "stale pool")
        if not self._pool_is_still_eligible(self.route.pool):
            return RouteSignal(self.route.route_id, False, "too contested")
        if not self._reference_is_trustworthy(reference):
            return RouteSignal(self.route.route_id, False, "reference mismatch")

        # Edge available to a taker in either direction, before costs.
        sell_cex_edge = (top_bid / reference - 1.0) * 10_000.0
        buy_cex_edge = (1.0 - top_ask / reference) * 10_000.0
        edge = max(sell_cex_edge, buy_cex_edge)
        self.screen_direction = 1 if sell_cex_edge >= buy_cex_edge else -1
        self.stats.best_edge_bps = max(self.stats.best_edge_bps, edge)
        self.spread_samples.add(edge)

        if not self._edge_is_plausible(edge):
            return RouteSignal(self.route.route_id, False, "implausible edge")

        threshold = self._screening_threshold(pool, reference)
        # Two things the screen used to decide are no longer decided here,
        # because it sees the feed, which runs about 30 s behind the chain.
        # Whether the drift model's gap is open is the trade's own
        # condition on the chain-confirmed price (see ``evaluate``): a gap
        # only the chain showed opened no sample, and a gap only the stale
        # feed showed opened a sample of zero. And a gap that looks closed
        # on the feed no longer forgets our own swap: if the pool itself
        # moved to close it, ``_reconcile_own_impact`` sees that on the
        # chain; if the exchange moved instead, our swap is still in the
        # pool.
        if edge >= threshold:
            if not self._reference_has_moved(reference):
                return RouteSignal(self.route.route_id, False, "stale repeat", edge)
            return RouteSignal(self.route.route_id, True, "taker edge", edge)

        resting = self.quote
        if resting is not None:
            if resting.has_bid and top_ask <= resting.bid_price:
                return RouteSignal(self.route.route_id, True, "bid crossed", edge)
            if resting.has_ask and top_bid >= resting.ask_price:
                return RouteSignal(self.route.route_id, True, "ask crossed", edge)
            drift = abs(deviation_bps(self.quote_reference_price, reference))
            if drift > self.config.strategy.deviation_threshold_bps:
                self._requote(pool, bridge_price_usd, reference, now)
                return RouteSignal(self.route.route_id, False, "requoted", edge)
            return RouteSignal(self.route.route_id, False, "resting", edge)

        if self.config.strategy.taker_only:
            # Nothing to take and no quote to rest: a quiet screen, not a
            # refused edge. Counting it as "edge never demonstrated" put
            # 35,216 of 35,970 screens on that line in the replay report.
            self.stats.no_gap_cycles += 1
            return RouteSignal(self.route.route_id, False, "no gap", edge)
        if not self._edge_has_been_demonstrated(pool, reference):
            self.stats.declined_unproven_edge += 1
            return RouteSignal(self.route.route_id, False, "unproven edge", edge)

        self._place(pool, bridge_price_usd, reference, now)
        return RouteSignal(self.route.route_id, False, "quoted", edge)

    def _screening_threshold(self, pool: Pool, reference: float) -> float:
        """Edge that justifies spending a request on full depth.

        Deliberately below the true break-even: the cheap pass sees only top
        of book, so it must not discard a route that a precise evaluation
        might still find profitable.
        """
        strategy = self.config.strategy
        if not strategy.auto_spread:
            return strategy.spread_bps * 0.5
        return max(strategy.min_spread_bps * 0.5, 10.0)

    # -- expensive pass -----------------------------------------------------

    def evaluate(
        self,
        pool: Pool,
        token_book: OrderBook,
        bridge_book: OrderBook | None,
        bridge_price_usd: float,
        now: float,
        price_source: str = "feed",
    ) -> list[TradeRecord]:
        """Price and settle whatever this tick makes executable.

        Runs steps 3a-5: test the resting quote for a fill, or cross the
        spread when the gap is wide enough to pay for a taker round trip.
        """
        self.last_book = token_book
        self.price_source = price_source
        # Open only if this evaluation's own chain-confirmed candidate turns
        # out marketable (``_note_trade_condition``).
        self.gap_open = False
        self.gap_direction = 0
        if price_source == "chain":
            self.stats.chain_confirmed_cycles += 1
            # Only the chain series describes how the pool really moves.
            # Feeding it the feed would measure the feed's refresh cadence
            # instead, which is the mistake that made a stale snapshot look
            # like a 128 bps model error. ``spot_price`` rather than a
            # DexPool field: what arrives here is the AMM snapshot. This
            # closes any sample opened last cycle; whether a new one opens
            # is decided below, once the trade condition is known.
            self.drift.observe(now, spot_price(pool))

        # The book we price against is the venue's snapshot less whatever
        # our own earlier fills took from it -- ours meaning every route's
        # on this market, since the memory is shared. A snapshot whose
        # sequence has not moved since this route's last fill is the very
        # book it already traded against, and is refused outright; another
        # route that filled there prices it reduced instead. The raw
        # snapshots are kept for the record and for remembering what this
        # cycle takes.
        raw_token_book, raw_bridge_book = token_book, bridge_book
        if self.config.execution.model_book_memory:
            token_memory = self.memory_for(token_book.symbol)
            if token_memory.unchanged_since_fill(token_book, self.route.route_id):
                self.stats.declined_book_unchanged += 1
                return []
            token_book = token_memory.effective(token_book, now)
            if bridge_book is not None:
                bridge_book = self.memory_for(bridge_book.symbol).effective(
                    bridge_book, now
                )
        self.last_book = token_book

        view = MarketView(
            route=self.route,
            pool=pool,
            token_book=token_book,
            bridge_book=bridge_book,
            bridge_price_usd=bridge_price_usd,
        )
        if not view.usable():
            return []

        reference = reference_price_usd(self.route, pool, bridge_price_usd)
        if reference <= 0 or not self._pool_is_fresh(now):
            return []
        if not self._pool_is_still_eligible(self.route.pool):
            return []
        if not self._reference_is_trustworthy(reference):
            return []
        # Everything above judged the observed pool, and so does the drift
        # observer and the repeat guard: our own impact must never leak into
        # what the chain is taken to have said. It only enters at execution.
        self._decay_own_impact(now)
        self._reconcile_own_impact(pool, now)

        dex_depth = dex_depth_cap_usd(
            pool, reference, self.config.strategy.max_dex_slippage
        )
        cex_depth = cex_depth_caps_usd(
            token_book, self.config.strategy.max_cex_slippage
        )
        sizes = compute_quote_sizes(
            self.route, self.inventory, self.config, dex_depth, cex_depth
        )

        spread = self._spread_for(pool, reference, sizes, token_book)
        rebalance = assess_inventory(self.route, self.inventory, self.config)
        bid_spread, ask_spread = self._apply_autorebalance(spread, rebalance)

        candidate = build_quote(
            route=self.route,
            pool=pool,
            bridge_price_usd=bridge_price_usd,
            bid_usd=sizes.bid_usd,
            ask_usd=sizes.ask_usd,
            spread_bps=spread,
            now=now,
            bid_spread_bps=bid_spread,
            ask_spread_bps=ask_spread,
        )

        records: list[TradeRecord] = []

        # Step 3a comes first. An order already resting in the book when the
        # market trades through it fills as a maker -- it cannot retroactively
        # decide to cross the spread instead. Checking marketability first
        # would misattribute those fills to the taker path, overstating taker
        # costs and understating the maker strategy the paper actually runs.
        record = self._try_fill(
            view,
            token_book,
            reference,
            bridge_price_usd,
            now,
            raw_token_book=raw_token_book,
            raw_bridge_book=raw_bridge_book,
        )
        if record is not None:
            records.append(record)
            self.quote = None
            return records

        # Nothing was resting at a crossed price. If a freshly computed quote
        # would be immediately marketable, the gap is open right now and can
        # be taken without waiting for a counterparty.
        bid_marketable, ask_marketable = quote_is_marketable(candidate, token_book)
        if raw_token_book is not token_book:
            # What the old model would have quoted: sized from the venue's
            # own snapshot, so the depth our fills removed is not also
            # removed from the size the comparison is made at.
            raw_sizes = compute_quote_sizes(
                self.route,
                self.inventory,
                self.config,
                dex_depth,
                cex_depth_caps_usd(raw_token_book, self.config.strategy.max_cex_slippage),
            )
            raw_candidate = build_quote(
                route=self.route,
                pool=pool,
                bridge_price_usd=bridge_price_usd,
                bid_usd=raw_sizes.bid_usd,
                ask_usd=raw_sizes.ask_usd,
                spread_bps=spread,
                now=now,
                bid_spread_bps=bid_spread,
                ask_spread_bps=ask_spread,
            )
            self._note_book_trim(
                raw_candidate, token_book, raw_token_book, bid_marketable, ask_marketable
            )
        if bid_marketable and not self._reference_has_moved(reference):
            bid_marketable = False
        if ask_marketable and not self._reference_has_moved(reference):
            ask_marketable = False
        self._note_trade_condition(pool, now, bid_marketable, ask_marketable)
        if bid_marketable or ask_marketable:
            record = self._execute_taker(
                view,
                candidate,
                bid_marketable,
                token_book,
                reference,
                bridge_price_usd,
                spread,
                now,
                raw_token_book=raw_token_book,
                raw_bridge_book=raw_bridge_book,
            )
            if record is not None:
                records.append(record)
            self.quote = None
            return records

        # Nothing crosses at a price that pays. That says nothing about our
        # earlier swap: it used to be forgotten here, including when the
        # repeat guard had fired because the pool had *not* moved -- the
        # one case where the swap is certainly still in it -- and the next
        # trade was priced on a pool that never carried it (+$1.24 on a
        # $257 trade into a $100k-a-side pool). It leaves only through
        # ``_reconcile_own_impact`` or by decaying.

        if self.config.strategy.taker_only:
            self.stats.no_gap_cycles += 1
            self.quote = None
            return records
        if not self._edge_has_been_demonstrated(view.pool, reference):
            self.stats.declined_unproven_edge += 1
            self.quote = None
            return records

        # Nothing was marketable, so this becomes a resting order -- and a
        # resting order must be priced for the worst fill it can receive,
        # not the size we hoped to trade. The candidate above was priced at
        # full size deliberately, because that is the right basis for asking
        # whether a gap is takeable right now; it is the wrong basis for an
        # order that will sit in the book and be filled at someone else's
        # choosing.
        resting_spread = self._spread_for(
            view.pool, reference, sizes, token_book, worst_case=True
        )
        resting_bid, resting_ask = self._apply_autorebalance(
            resting_spread, rebalance
        )
        self.quote = build_quote(
            route=self.route,
            pool=view.pool,
            bridge_price_usd=bridge_price_usd,
            bid_usd=sizes.bid_usd,
            ask_usd=sizes.ask_usd,
            spread_bps=resting_spread,
            now=now,
            bid_spread_bps=resting_bid,
            ask_spread_bps=resting_ask,
        )
        self.quote_reference_price = reference
        self.quote_bridge_price = bridge_price_usd
        self.stats.quotes_placed += 1
        return records

    def observe_chain(self, now: float, pool: Pool) -> None:
        """Feed a chain read taken outside evaluation to the drift model.

        The engine reads a route's pool again on the cycle after its gap
        was open, whether or not the screen flags it again.  Without that
        the drift model would only ever see gaps that stayed open long
        enough to be flagged twice, which is exactly the sample that makes
        closing look rare.

        A follow-up read only closes the sample the last evaluation opened;
        it cannot open one, since without a book there is no trade
        condition to test.
        """
        self.stats.followup_observations += 1
        self.drift.observe(now, spot_price(pool))
        self.gap_open = False
        self.gap_direction = 0

    def _note_trade_condition(
        self, pool: Pool, now: float, bid_marketable: bool, ask_marketable: bool
    ) -> None:
        """Open a drift sample when the chain-confirmed candidate is tradeable.

        This is the event the drift draw is used for -- a taker cycle sent
        into an open gap -- so it is the event the sample is conditioned
        on, and the engine reads the pool again next cycle because of it.
        Only a chain-confirmed price counts: the feed's lag is what made
        the old trigger fire on gaps the chain had already closed.

        A bid that crosses means the exchange ask sits below the pool, which
        closes by the pool falling; an ask that crosses, by the pool rising.
        """
        if self.price_source != "chain" or not (bid_marketable or ask_marketable):
            return
        self.gap_open = True
        self.gap_direction = -1 if bid_marketable else 1
        self.drift.open_gap(now, spot_price(pool), self.gap_direction)

    # -- internals ----------------------------------------------------------

    def _spread_for(
        self,
        pool: Pool,
        reference: float,
        sizes,
        token_book: OrderBook | None,
        worst_case: bool = False,
    ) -> float:
        """Choose ``rho`` at the size this route can actually trade.

        ``token_book`` is optional because the cheap screening pass has not
        fetched depth yet.  Its only use is estimating the taker slippage a
        triangular cycle pays, so when it is missing the last known book is
        used and, failing that, the term is simply omitted -- the spread is
        recomputed exactly before anything executes.

        ``worst_case`` prices for the smallest fill that would be accepted
        rather than the size quoted, which is what a resting order requires.
        A maker does not choose its fill size: the order rests at one price
        and the market takes whatever it wants of it, bounded by the depth
        that happens to cross.  Because gas is fixed, a partial fill is
        strictly worse per dollar -- in the verification run every maker
        fill arrived smaller than quoted, and gas alone came to 52-148 bps
        against quoted spreads of 71-88 bps.  All seven lost, with drift
        near zero: not adverse selection, simply a price that never covered
        the cost of the size that actually arrived.  A quote priced for its
        worst permitted fill is profitable at every fill it can get.
        """
        from ..core.amm import Side, slippage_exact

        if worst_case:
            notional = self.economic_notional_floor()
        else:
            notional = max(
                sizes.bid_usd, sizes.ask_usd, self.config.capital.min_trade_usd
            )
        token_quantity = notional / reference if reference > 0 else 0.0
        dex_slippage = (
            slippage_exact(pool, token_quantity, Side.SELL_BASE)
            if token_quantity > 0
            else 0.0
        )
        cex_slippage = 0.0
        if self.route.strategy is Strategy.TRIANGULAR:
            book = token_book if token_book is not None else self.last_book
            if book is not None and token_quantity > 0:
                probe = book.sell_base(token_quantity)
                if not probe.is_empty:
                    cex_slippage = abs(probe.slippage)
        # A resting quote's token leg is a limit order; a candidate quote is
        # priced as the taker cycle it becomes if it turns out marketable.
        return choose_spread_bps(
            self.route,
            self.config,
            notional,
            dex_slippage,
            cex_slippage,
            style="maker" if worst_case else "taker",
        )

    def _apply_autorebalance(self, spread: float, rebalance) -> tuple[float, float]:
        """Narrow one side's spread to refill a depleted bucket.

        Section 2.2's trade-off: a thinner spread raises fill probability on
        the side that restores inventory, avoiding ``C_travel`` at the cost
        of a slimmer margin.  The paper's SEI system reduces by 30 bps and
        accepts trades worth "around 0 basis points"; with the default
        30 bps target margin that lands exactly at break-even.  The floor
        stops a larger configured reduction from quoting arbitrarily deep
        into a loss.
        """
        if rebalance.side == "none":
            return spread, spread
        reduction = self.config.strategy.autorebalance_bps
        floor = self.config.strategy.min_spread_bps
        if rebalance.side == "bid":
            return max(floor, spread - reduction), spread
        return spread, max(floor, spread - reduction)

    def _place(
        self, pool: Pool, bridge_price_usd: float, reference: float, now: float
    ) -> None:
        """Cheap-pass placement, sized from inventory and pool depth.

        The spread must be derived from this route's own break-even exactly
        as it is on the execution path.  A quote resting inside its own cost
        is not a conservative quote -- it is a standing offer to lose money,
        because the only orders that ever cross it are the ones that make it
        unprofitable.
        """
        cex_depth = (
            cex_depth_caps_usd(self.last_book, self.config.strategy.max_cex_slippage)
            if self.last_book is not None
            else float("inf")
        )
        sizes = compute_quote_sizes(
            self.route,
            self.inventory,
            self.config,
            dex_depth_cap_usd(pool, reference, self.config.strategy.max_dex_slippage),
            cex_depth,
        )
        if not sizes.any_quotable:
            return

        # Quote no larger than we are actually willing to fill.  The spread
        # is derived from break-even at the quoted size, so a quote priced
        # for $300 and then trimmed to $10 at fill time carries a spread
        # that no longer covers its own costs: the seven maker fills that
        # survived the gas floor in the thirty-minute run were quoted at
        # ~86 bps and filled at $10-$24, where gas alone is 60-145 bps.
        # Every one of them lost. Constraining the order rather than the
        # fill is also what a real operator does -- you place the size you
        # mean, instead of placing a large order and hoping.
        budget = self.participation_budget_usd(now)
        sizes.bid_usd = min(sizes.bid_usd, budget)
        sizes.ask_usd = min(sizes.ask_usd, budget)

        # A quote sized below the gas floor can only ever fill into a loss,
        # so it is not placed at all rather than placed and refused later.
        floor = self.economic_notional_floor()
        if max(sizes.bid_usd, sizes.ask_usd) < floor:
            self.stats.declined_uneconomic_size += 1
            return
        if sizes.bid_usd < floor:
            sizes.bid_usd = 0.0
        if sizes.ask_usd < floor:
            sizes.ask_usd = 0.0

        spread = self._spread_for(pool, reference, sizes, None, worst_case=True)
        rebalance = assess_inventory(self.route, self.inventory, self.config)
        bid_spread, ask_spread = self._apply_autorebalance(spread, rebalance)

        self.quote = build_quote(
            route=self.route,
            pool=pool,
            bridge_price_usd=bridge_price_usd,
            bid_usd=sizes.bid_usd,
            ask_usd=sizes.ask_usd,
            spread_bps=spread,
            now=now,
            bid_spread_bps=bid_spread,
            ask_spread_bps=ask_spread,
        )
        self.quote_reference_price = reference
        self.quote_bridge_price = bridge_price_usd
        self.stats.quotes_placed += 1

    def _requote(
        self, pool: Pool, bridge_price_usd: float, reference: float, now: float
    ) -> None:
        """Step 4: cancel and re-place after a price deviation."""
        self.stats.requotes += 1
        self._place(pool, bridge_price_usd, reference, now)

    def _try_fill(
        self,
        view: MarketView,
        token_book: OrderBook,
        reference: float,
        bridge_price_usd: float,
        now: float,
        raw_token_book: OrderBook | None = None,
        raw_bridge_book: OrderBook | None = None,
    ) -> TradeRecord | None:
        """Step 3a/5: settle a resting quote that the market crossed."""
        resting = self.quote
        if resting is None:
            return None
        if self._transfers_suspended():
            self.stats.declined_transfers_suspended += 1
            self.quote = None
            return None

        side = ""
        fill_price = 0.0
        available = 0.0
        if resting.has_bid and token_book.best_ask <= resting.bid_price:
            side, fill_price = "bid", resting.bid_price
            available = token_book.quote_notional_available_at_or_better(
                resting.bid_price, "bid"
            )
            quoted = resting.bid_usd
        elif resting.has_ask and token_book.best_bid >= resting.ask_price:
            side, fill_price = "ask", resting.ask_price
            available = token_book.quote_notional_available_at_or_better(
                resting.ask_price, "ask"
            )
            quoted = resting.ask_usd
        else:
            return None

        notional = self._cap_to_participation(min(quoted, available), now)
        if notional < self.economic_notional_floor():
            self.stats.declined_uneconomic_size += 1
            return None

        # A filled bid is sold on chain, a filled ask bought back on chain.
        dex_side = Side.SELL_BASE if side == "bid" else Side.BUY_BASE
        pricing = self._pricing_pool(view.pool, dex_side, now)
        trip = execute_maker_cycle(
            view.with_pool(pricing), side, notional, fill_price, self.config
        )
        self._note_own_impact(trip, view.pool, pricing)
        self.stats.fills += 1
        spread = (
            resting.bid_spread_bps if side == "bid" else resting.ask_spread_bps
        )
        record = self._settle(
            trip,
            style="maker",
            side=side,
            reference=reference,
            bridge_price_usd=bridge_price_usd,
            spread_bps=spread,
            now=now,
        )
        if record is not None:
            # The limit fill is not walked, so what it took from the book
            # is reconstructed from the crossing levels it filled against.
            from ..core.orderbook import BookFill

            taken = (
                token_book.buy_with_quote(notional)
                if side == "bid"
                else token_book.sell_base(notional / fill_price)
            )
            trip.fills.append(
                BookFill(
                    self.route.cex_symbol, "asks" if side == "bid" else "bids", taken
                )
            )
            self._remember_cycle(
                trip,
                raw_token_book if raw_token_book is not None else token_book,
                raw_bridge_book if raw_bridge_book is not None else view.bridge_book,
                view.pool,
                now,
            )
        return record

    def _execute_taker(
        self,
        view: MarketView,
        candidate: Quote,
        bid_marketable: bool,
        token_book: OrderBook,
        reference: float,
        bridge_price_usd: float,
        spread_bps: float,
        now: float,
        raw_token_book: OrderBook | None = None,
        raw_bridge_book: OrderBook | None = None,
    ) -> TradeRecord | None:
        """Cross the spread on both venues when the gap is already open.

        A quote that would be immediately marketable is not a resting order;
        it is a live gap. Buying at the CEX and selling on-chain (or the
        reverse) captures it without waiting for anyone to trade against us.
        """
        # A token the exchange has stopped moving cannot be rebalanced, so
        # no new cycle is opened on it. KuCoin suspended COQ during the
        # 24-hour run and the route kept trading for hours.
        if self._transfers_suspended():
            self.stats.declined_transfers_suspended += 1
            return None
        # A gap in a direction the balances cannot fund is not a trade, however
        # wide. Counted apart from the gas floor so a run can show how much of
        # its opportunity it simply had no inventory for.
        if self._inventory_available_usd(bid=bid_marketable) < self.config.capital.min_trade_usd:
            self.stats.declined_no_inventory += 1
            return None

        # Size against the depth that actually crosses the quote. Anything
        # deeper in the book is priced worse than the spread this route needs
        # to clear its costs, so trading it would give the profit back.
        if bid_marketable:
            direction = Direction.BUY_CEX_SELL_DEX
            our_side, price = "bid", candidate.bid_price
            quoted = candidate.bid_usd
        else:
            direction = Direction.BUY_DEX_SELL_CEX
            our_side, price = "ask", candidate.ask_price
            quoted = candidate.ask_usd
        crossing = token_book.quote_notional_available_at_or_better(price, our_side)
        notional = min(quoted, crossing)
        notional = self._cap_to_participation(notional, now)
        if notional < self.economic_notional_floor():
            self.stats.declined_uneconomic_size += 1
            return None

        # The DEX leg of a buy-CEX cycle sells base; of a buy-DEX cycle,
        # buys it. Our own earlier swaps are still in the pool for pricing
        # purposes if they make this one worse.
        dex_side = (
            Side.SELL_BASE if direction is Direction.BUY_CEX_SELL_DEX else Side.BUY_BASE
        )
        pricing = self._pricing_pool(view.pool, dex_side, now)
        trip = execute_taker_cycle(
            view.with_pool(pricing), direction, notional, self.config
        )
        self._note_own_impact(trip, view.pool, pricing)
        # A taker chooses whether to send the transaction, and by this point
        # every input to the outcome is known: the AMM output follows from
        # the reserves, the CEX fill from the book, and gas is fixed. So a
        # cycle that prices out negative here is simply not sent. This is a
        # decision, not a suppressed loss -- the loss only exists if we act.
        #
        # The floor applies here, to the decision, and nowhere else. A cycle
        # sent at or above it is booked whatever the pool does in flight:
        # erasing one that drifted into (0, floor) erased its fills and its
        # swap too, and the next cycle ate the same resting order again.
        if trip.profit_usd <= 0.0:
            self.stats.declined_unprofitable_taker += 1
            return None
        if trip.profit_usd < self.config.capital.min_profit_usd:
            self.stats.declined_below_floor += 1
            return None
        # A win too large to believe is bad data, exactly as a gap too large
        # to believe is. The screening ceiling only sees the edge we measure
        # going in; AIN priced out at 2,474 bps on the way out and booked
        # $496.69 -- 78% of a run -- on a pool whose own capacity model said
        # zero. Refusing an implausible *outcome* closes the side of that
        # guard which was open.
        if not self._outcome_is_believable(trip, direction):
            self.stats.rejected_implausible_outcome += 1
            logger.debug(
                "%s: implausible outcome %.0f bps not booked",
                self.route.route_id,
                trip.realised_spread_bps,
            )
            return None
        # Everything above decided on the price we can see, which is right:
        # that is genuinely all a taker knows. What follows is the part the
        # engine could not previously represent -- the pool moving while
        # the transaction is in flight, which is how a decided win becomes
        # a loss. The decision stands; only the outcome is displaced.
        #
        # A displacement needs evidence about this route's own gaps. Its
        # first trade had none and borrowed other routes' follow-ups, which
        # close at about 0 bps where AKE and MUBARAK reverse by 60-270: the
        # 55-engine replay booked them as winners in 17 and 22 engines
        # where the recording lost. The route has already opened a sample
        # on this gap (``_note_trade_condition``), so it waits one cycle.
        if (
            self.config.execution.model_drift
            and self.config.execution.require_own_followup
            and self.price_source == "chain"
            and self.drift.conditional_count == 0
        ):
            self.stats.declined_no_own_followup += 1
            return None
        self._apply_execution_drift(trip, direction)
        self.stats.taker_executions += 1
        record = self._settle(
            trip,
            style="taker",
            side=direction.value,
            reference=reference,
            bridge_price_usd=bridge_price_usd,
            spread_bps=spread_bps,
            now=now,
        )
        if record is not None:
            self._remember_cycle(
                trip,
                raw_token_book if raw_token_book is not None else token_book,
                raw_bridge_book if raw_bridge_book is not None else view.bridge_book,
                view.pool,
                now,
            )
        return record

    # -- what our own trades leave behind -----------------------------------

    def _note_book_trim(
        self,
        candidate: Quote,
        effective: OrderBook,
        raw: OrderBook,
        bid_marketable: bool,
        ask_marketable: bool,
    ) -> None:
        """Count what the venue's snapshot offered that we had already taken.

        Measured where marketability is decided rather than inside the
        taker path, so a cycle the old model would have traded is counted
        even when the reduced book no longer crosses at all -- which is the
        whole effect on a route that ate the same bid every cycle.
        """
        raw_bid, raw_ask = quote_is_marketable(candidate, raw)
        trimmed = 0.0
        for marketable_raw, our_side, price in (
            (raw_bid, "bid", candidate.bid_price),
            (raw_ask, "ask", candidate.ask_price),
        ):
            if not marketable_raw:
                continue
            crossing_raw = raw.quote_notional_available_at_or_better(price, our_side)
            crossing = effective.quote_notional_available_at_or_better(price, our_side)
            trimmed += max(0.0, crossing_raw - crossing)
        if trimmed > 0:
            self.stats.book_trim_usd += trimmed
        if (raw_bid or raw_ask) and not (bid_marketable or ask_marketable):
            self.stats.declined_book_consumed += 1

    def _remember_cycle(
        self,
        trip: RoundTrip,
        token_book: OrderBook,
        bridge_book: OrderBook | None,
        observed_pool: Pool,
        now: float,
    ) -> None:
        """Record what a booked cycle took from the books and the pool."""
        if self.config.execution.model_book_memory:
            for taken in trip.fills:
                if taken.symbol == self.route.cex_symbol:
                    book = token_book
                elif bridge_book is not None and taken.symbol == bridge_book.symbol:
                    book = bridge_book
                else:
                    continue
                self.memory_for(taken.symbol).record(
                    taken.symbol, taken.book_side, taken.fill, now, book,
                    owner=self.route.route_id,
                )
        if self.config.execution.model_own_impact and trip.dex_swap is not None:
            side, amount = trip.dex_swap[0], trip.dex_swap[1]
            self._pending_swaps.append((side, amount, now))
            self._update_impact_anchor(observed_pool, now)

    def _pending_amounts(self, now: float | None) -> list[tuple[Side, float]]:
        """Our pending swaps at the size they still hold in the pool.

        Each decays with ``own_impact.half_life_seconds`` from when it was
        placed: other traders' moves on these pools kept 51-90% of their
        size after 300 s, and ours is no different in kind, so the default
        is the slowest of those (see ``OwnImpactConfig``). An entry
        without a timestamp, or a call without ``now``, is taken whole.
        """
        half_life = self.config.own_impact.half_life_seconds
        amounts: list[tuple[Side, float]] = []
        for entry in self._pending_swaps:
            side, amount = entry[0], entry[1]
            placed = entry[2] if len(entry) > 2 else None
            if now is not None and placed is not None and half_life > 0:
                amount *= 0.5 ** (max(0.0, now - placed) / half_life)
            amounts.append((side, amount))
        return amounts

    def _apply_pending(self, pool: Pool, now: float | None) -> Pool:
        moved = pool
        for side, amount in self._pending_amounts(now):
            if amount > 0:
                moved, _ = apply_swap(moved, amount, side)
        return moved

    def _decay_own_impact(self, now: float) -> None:
        """Drop pending swaps that have decayed to nothing."""
        half_life = self.config.own_impact.half_life_seconds
        if not self._pending_swaps or half_life <= 0:
            return
        horizon = IMPACT_FORGET_HALF_LIVES * half_life
        kept = [
            entry
            for entry in self._pending_swaps
            if len(entry) < 3 or now - entry[2] <= horizon
        ]
        expired = len(self._pending_swaps) - len(kept)
        if not expired:
            return
        self.stats.own_impact_expired += expired
        if kept:
            self._pending_swaps[:] = kept
        else:
            self._clear_own_impact()

    def _pricing_pool(self, observed: Pool, dex_side: Side, now: float | None = None) -> Pool:
        """The pool this cycle's DEX leg is priced against.

        Our earlier swaps stay in the pool until real flow has done the
        same job (:meth:`_reconcile_own_impact`), fading with time.  They
        are applied only where they make this cycle's price worse: a swap
        we sold into cannot make a later buy cheaper, because a fill that
        never happened must not manufacture an edge in the other direction.
        """
        if not self.config.execution.model_own_impact or not self._pending_swaps:
            return observed
        try:
            moved = self._apply_pending(observed, now)
        except ValueError:
            return observed
        before, after = spot_price(observed), spot_price(moved)
        adverse = (dex_side is Side.SELL_BASE and after < before) or (
            dex_side is Side.BUY_BASE and after > before
        )
        return moved if adverse else observed

    def _note_own_impact(self, trip: RoundTrip, observed: Pool, pricing: Pool) -> None:
        if pricing is observed:
            return
        bps = (spot_price(pricing) / spot_price(observed) - 1.0) * 10_000.0
        trip.legs.append({"leg": "own impact", "bps": round(bps, 3)})
        self.stats.impacted_cycles += 1

    def _update_impact_anchor(self, observed: Pool, now: float | None = None) -> None:
        try:
            moved = self._apply_pending(observed, now)
        except ValueError:
            self._clear_own_impact()
            return
        self._impact_anchor = (spot_price(observed), spot_price(moved))
        self._impact_anchor_pool = observed

    def _reconcile_own_impact(self, observed: Pool, now: float | None = None) -> None:
        """Forget our pending swaps once the market has moved past them.

        When the observed price has travelled, in the direction our swaps
        pushed, at least as far as they would (still, after decay) have
        pushed it, other flow has done what our trade would have done -- the
        substitute-flow assumption -- and carrying the impact further would
        double it.  This and decay are the only ways a pending swap leaves.
        """
        if not self._pending_swaps or self._impact_anchor is None:
            return
        before, after = self._impact_anchor
        if now is not None and self._impact_anchor_pool is not None:
            try:
                after = spot_price(self._apply_pending(self._impact_anchor_pool, now))
            except ValueError:
                pass
        spot = spot_price(observed)
        if (
            after == before
            or (after < before and spot <= after)
            or (after > before and spot >= after)
        ):
            self.stats.own_impact_reconciled += 1
            self._clear_own_impact()

    def _clear_own_impact(self) -> None:
        self._pending_swaps.clear()
        self._impact_anchor = None
        self._impact_anchor_pool = None

    def _settle(
        self,
        trip: RoundTrip,
        style: str,
        side: str,
        reference: float,
        bridge_price_usd: float,
        spread_bps: float,
        now: float,
    ) -> TradeRecord | None:
        """Book a completed cycle and record the drift it experienced."""
        if trip.aborted:
            self.stats.aborted_cycles += 1
            logger.debug("cycle aborted for %s: %s", self.route.route_id, trip.aborted_reason)
            return None

        # A cycle that reaches here happened: a taker was sent (the floor
        # applied to that decision, in ``_execute_taker``) or a resting
        # order was filled. What it made after the pool moved in flight is
        # its outcome, not a second decision, so it is booked whatever it
        # is. Refusing a sent cycle that drifted into (0, floor) erased its
        # fills, its swap and its inventory spend with it -- five cycles in
        # runs/real1 -- and the next cycle ate the same order again.
        if trip.profit_usd < self.config.capital.min_profit_usd:
            self.stats.sent_below_floor += 1
        if any(leg.get("leg") == "own impact" for leg in trip.legs):
            self.stats.impacted_trades += 1

        self.ledger.merge(trip.ledger)
        self.realised_profit_usd += trip.profit_usd
        self.traded_notional_usd += trip.notional_usd
        self.last_trade_reference = reference
        self._spend_inventory(
            bid=side in ("bid", Direction.BUY_CEX_SELL_DEX.value),
            notional=trip.notional_usd,
        )
        self.inventory.cex_settlement_usd = max(
            0.0, self.inventory.cex_settlement_usd + trip.profit_usd
        )

        dex_drift = (
            deviation_bps(self.quote_reference_price, reference)
            if self.quote_reference_price > 0
            else 0.0
        )
        cex_drift = (
            deviation_bps(self.quote_bridge_price, bridge_price_usd)
            if self.quote_bridge_price > 0
            else 0.0
        )

        record = TradeRecord(
            route_id=self.route.route_id,
            token=self.route.token_symbol,
            strategy=self.route.strategy.value,
            style=style,
            side=side,
            timestamp=now,
            notional_usd=trip.notional_usd,
            profit_usd=trip.profit_usd,
            realised_spread_bps=trip.realised_spread_bps,
            spread_bps=spread_bps,
            dex_drift_bps=dex_drift,
            cex_drift_bps=cex_drift,
            aborted_reason="",
            costs=trip.ledger.as_dict(),
            legs=trip.legs,
            price_source=self.price_source,
            counterfactual=self._counterfactual(trip),
            gas_source=self.gas_source,
        )
        self.trades.append(record)
        self._rebalance(now, reference, bridge_price_usd)
        return record

    def _counterfactual(self, trip: RoundTrip) -> dict:
        """What the cycle would have booked under the assumptions the audit removed.

        Computed from the settled legs rather than by re-running the cycle,
        so nothing is duplicated and the numbers describe this exact fill:

        * ``flat_fee_profit_usd`` -- profit with every CEX leg charged the
          configured flat schedule instead of the market's own class fee,
          which is what every run before the audit reported;
        * ``own_impact_bps`` -- how far our earlier swap moved the price
          this cycle was executed at, and its rough dollar cost;
        * ``drift_usd`` and ``drift_capped_usd`` -- the in-flight move
          applied, and how much favourable drift the observed-gap cap took
          back.
        """
        from ..core.costs import kucoin_fees

        schedule = self.config.fees
        flat_maker, flat_taker = kucoin_fees(
            schedule.cex_maker_fee,
            schedule.cex_taker_fee,
            kcs_discount=schedule.kcs_discount,
            holds_kcs=schedule.holds_kcs,
        )
        paid = flat = 0.0
        impact_bps = drift_usd = capped_usd = 0.0
        for leg in trip.legs:
            name = leg.get("leg", "")
            if name == "own impact":
                impact_bps = float(leg.get("bps", 0.0))
                continue
            if name == "execution drift":
                drift_usd = float(leg.get("usd", 0.0))
                capped_usd = float(leg.get("capped_usd", 0.0))
                continue
            fee = leg.get("fee_usd")
            if fee is None:
                continue
            if "usd_in" in leg:
                gross = float(leg["usd_in"]) + float(fee)
            elif "usd_out" in leg:
                gross = float(leg["usd_out"]) - float(fee)
            else:
                continue
            rate = flat_maker if "limit" in name else flat_taker
            paid += float(fee)
            flat += gross * rate
        return {
            "flat_fee_profit_usd": round(trip.profit_usd + paid - flat, 6),
            "cex_fees_paid_usd": round(paid, 6),
            "cex_fees_flat_usd": round(flat, 6),
            "own_impact_bps": round(impact_bps, 3),
            "own_impact_cost_usd": round(abs(impact_bps) / 10_000.0 * trip.notional_usd, 6),
            "drift_usd": round(drift_usd, 6),
            "drift_capped_usd": round(capped_usd, 6),
        }

    def _transfers_suspended(self) -> bool:
        """Whether the exchange has stopped moving the token or the quote asset.

        Unknown is not suspended: discovery already required a token that
        moves both ways, and a route whose quote asset the exchange does
        not list on this chain has simply never been able to rotate it.
        """
        token = self.route.chain_token
        if token is not None and not (token.withdrawal_enabled and token.deposit_enabled):
            return True
        quote = self.route.quote_chain_token
        if quote is not None and not (quote.withdrawal_enabled and quote.deposit_enabled):
            return True
        return False

    def _inventory_available_usd(self, bid: bool) -> float:
        """How much of one direction the route's balances can still fund.

        The same buckets ``compute_quote_sizes`` caps each side by: a bid
        (buy at the CEX, sell on chain) spends exchange settlement funds and
        on-chain token, plus the exchange bridge asset on a triangular route;
        an ask spends exchange token and on-chain quote.
        """
        inventory = self.inventory
        if bid:
            terms = [inventory.cex_settlement_usd, inventory.dex_token_usd]
            if self.route.strategy is Strategy.TRIANGULAR:
                terms.append(inventory.cex_bridge_usd)
        else:
            terms = [inventory.cex_token_usd, inventory.dex_quote_usd]
        return min(terms)

    def _spend_inventory(self, bid: bool, notional: float) -> None:
        """Move a settled cycle's notional between the buckets its legs touch.

        Until this existed nothing spent inventory at all: the only write to
        any bucket added profit. So a route could trade one way without
        limit, and did -- AKE pushed $17,340 of net one-directional flow on
        $1,000 of capital in a single run, 17 times what it held, with zero
        rotations because no bucket ever emptied. Replayed through these
        flows that run keeps 25% of its profit; the twelve-hour run keeps 41%.

        Flows are net of each leg and valued at the trade's own price, so
        the total is conserved and only profit changes it.

        * bid, two-point: settlement -> CEX token, on-chain token -> quote
        * bid, triangular: the CEX bridge sold stands in for settlement
        * ask: the mirror image
        """
        inventory = self.inventory
        triangular = self.route.strategy is Strategy.TRIANGULAR
        if bid:
            inventory.dex_token_usd = max(0.0, inventory.dex_token_usd - notional)
            inventory.dex_quote_usd += notional
            inventory.cex_token_usd += notional
            if triangular:
                inventory.cex_bridge_usd = max(0.0, inventory.cex_bridge_usd - notional)
            else:
                inventory.cex_settlement_usd = max(
                    0.0, inventory.cex_settlement_usd - notional
                )
        else:
            inventory.cex_token_usd = max(0.0, inventory.cex_token_usd - notional)
            inventory.dex_quote_usd = max(0.0, inventory.dex_quote_usd - notional)
            inventory.dex_token_usd += notional
            if triangular:
                inventory.cex_bridge_usd += notional
            else:
                inventory.cex_settlement_usd += notional

    def _rebalance(
        self, now: float, token_price_usd: float, bridge_price_usd: float
    ) -> None:
        """Refill any low bucket from its counterpart at the other venue.

        Four transfers exist, and each waits for the chain: token withdrawn
        to the chain or deposited to the exchange, and the quote asset --
        stablecoin or bridge -- moved either way.  Until this existed only
        the first happened, instantly, so a route that kept buying at the
        exchange ran out of settlement funds and simply stopped.

        A bucket is refilled when it has been below its low mark for the
        configured patience, nothing is already on its way there, and the
        source can spare the amount without falling below its own mark.
        The patience exists because the opposite gap refills a bucket for
        nothing when it comes, and a withdrawal fee can exceed the profit of
        the trade that emptied the bucket.  Fees and gas are paid out of
        profit (Eq. 9), which the report shows as travel cost.
        """
        inventory = self.inventory
        inventory.settle_transit(now)
        rotation = self.config.rotation
        if not rotation.enabled:
            return
        capital = self.config.capital.total_usd
        low_mark = capital / 4.0 * self.config.strategy.inventory_low_fraction
        amount = capital * rotation.rotation_fraction
        triangular = self.route.strategy is Strategy.TRIANGULAR
        cex_quote_bucket = "cex_bridge_usd" if triangular else "cex_settlement_usd"
        quote_price = bridge_price_usd if triangular else 1.0
        moves = (
            ("cex_token_usd", "dex_token_usd", token_price_usd),
            ("dex_token_usd", "cex_token_usd", token_price_usd),
            (cex_quote_bucket, "dex_quote_usd", quote_price),
            ("dex_quote_usd", cex_quote_bucket, quote_price),
        )
        for source, destination, price in moves:
            if getattr(inventory, destination) >= low_mark:
                self._low_since.pop(destination, None)
                continue
            since = self._low_since.setdefault(destination, now)
            if now - since < rotation.patience_seconds:
                continue
            if inventory.pending_usd(destination) > 0:
                continue
            if getattr(inventory, source) < amount + low_mark:
                continue
            # A route pays for a transfer out of what it has already netted.
            multiple = rotation.min_net_earnings_multiple
            if multiple > 0:
                quote = rotate(
                    self.route, inventory, source, destination, amount,
                    self.config, self.ledger, price, now, preview=True,
                )
                if quote.ok and self.realised_profit_usd < multiple * quote.cost_usd:
                    self.stats.rotations_unearned += 1
                    continue
            outcome = rotate(
                self.route, inventory, source, destination, amount,
                self.config, self.ledger, price, now,
            )
            if outcome.ok:
                self.stats.rotations += 1
                self.stats.travel_cost_usd += outcome.cost_usd
                self.realised_profit_usd -= outcome.cost_usd
                logger.debug(
                    "%s: moving $%.0f %s -> %s, $%.2f cost, lands in %.0fs",
                    self.route.route_id, amount, source, destination,
                    outcome.cost_usd, outcome.arrives_in_seconds,
                )
            else:
                self.stats.rotations_refused += 1
