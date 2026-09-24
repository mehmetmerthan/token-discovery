"""Aggregate simulation output into a per-token suitability ranking.

The question the run exists to answer is which tokens are worth arbitraging.
Two independent answers are produced for each one and both are reported,
because either alone is misleading over a short window:

*Realised* -- what the simulated bots actually earned.  Authoritative when
trades occurred, but a short run can easily observe zero fills on a token
that is genuinely tradeable, simply because no counterparty crossed the
quote during the window.

*Structural* -- how far the observed cross-exchange gap exceeded the route's
break-even cost, how often, and at what size the venues could absorb.  This
is available from the first tick and does not depend on a fill arriving, but
it projects rather than measures.

A token that scores well on both is a genuine candidate.  One that scores
well structurally but realises nothing is a candidate whose opportunities
were not captured in this window.  One that scores well only on realised
profit is likely a small-sample artefact, which the trade count exposes.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from ..config import Config
from ..core.costs import CostLedger
from ..core.models import Direction, Route, Strategy
from ..core.profit import monthly_equivalent, return_on_investment
from ..sim.bot import RouteBot, TradeRecord

# Share of cycles showing a cost-clearing gap above which the "edge" is
# treated as a standing price difference rather than an opportunity. Real
# dislocations close: AERO showed one in 39% of cycles, VIRTUAL in 68%.
# GIGGLE, whose 5% transfer tax made its gap uncapturable, showed one in
# 100% of 4,318 cycles and was ranked first because of it.
PERSISTENT_GAP_RATE = 0.97

# ...and how far above cost that gap must sit. Frequency alone is not enough:
# TUT showed a gap in 100% of cycles at 90 bps against a 55 bps break-even,
# which is a small steady edge on a cheap chain, not an unreachable price.
# GIGGLE's 5% tax put its gap at 5.8x its break-even. Requiring both
# conditions separates "consistently slightly profitable" from "permanently
# uncapturable", which frequency on its own cannot do.
PERSISTENT_GAP_MULTIPLE = 3.0
from ..sim.engine import SimulationResult
from ..sim.quoting import breakeven_spread_bps, cex_depth_caps_usd


@dataclass
class RouteSummary:
    """Per-route outcome, structural and realised."""

    route: Route
    trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    profit_usd: float = 0.0
    """Net: the trades' profit less the transfers paid to keep trading."""
    gross_profit_usd: float = 0.0
    """The trades' profit alone, before inventory transfers.

    runs/real1 printed this as its net profit: $69.68, of which $39.76 went
    on withdrawal fees and deposit gas, leaving $29.92.
    """
    notional_usd: float = 0.0
    realised_spread_bps: float = 0.0
    breakeven_bps: float = 0.0
    edge_mean_bps: float = 0.0
    edge_p90_bps: float = 0.0
    edge_max_bps: float = 0.0
    opportunity_rate: float = 0.0
    capacity_usd: float = 0.0
    cex_depth_bid_usd: float | None = None
    """Exchange depth our bid would walk (the asks), within the slippage
    budget of their touch; ``None`` when no book was ever seen."""
    cex_depth_ask_usd: float | None = None
    """The same for our ask, which walks the bids."""
    max_notional_usd: float | None = None
    """Measured depth ceiling: the largest size the router was seen to honour.

    ``None`` means the pool was never audited. Distinguishing that from a
    measured zero is the whole point -- an unasked question must never read
    as a clean answer.
    """
    ticks: int = 0
    quotes_placed: int = 0
    requotes: int = 0
    aborted_cycles: int = 0
    declined_below_floor: int = 0
    sent_below_floor: int = 0
    rotations: int = 0
    rejected_reference_mismatch: int = 0
    rejected_implausible_edge: int = 0
    rejected_stale_repeat: int = 0
    rejected_stale_pool: int = 0
    declined_unproven_edge: int = 0
    declined_uneconomic_size: int = 0
    declined_unprofitable_taker: int = 0
    declined_no_own_followup: int = 0
    """Taker cycles held back until the route had a drift follow-up of its own."""
    no_gap_cycles: int = 0
    """Taker-only cycles with nothing to take (not the maker gate)."""
    chain_confirmed_cycles: int = 0
    rejected_turnover: int = 0
    rejected_implausible_outcome: int = 0
    declined_participation: int = 0
    trimmed_to_participation: int = 0
    declined_shallow_pool: int = 0
    trimmed_to_depth: int = 0
    declined_no_inventory: int = 0
    drifted_trades: int = 0
    undrifted_trades: int = 0
    drift_cost_usd: float = 0.0
    drift_gain_usd: float = 0.0
    drift_gain_capped: int = 0
    drift_gain_capped_usd: float = 0.0
    taker_executions: int = 0
    fills: int = 0
    declined_book_unchanged: int = 0
    declined_book_consumed: int = 0
    book_trim_usd: float = 0.0
    impacted_trades: int = 0
    impacted_cycles: int = 0
    own_impact_reconciled: int = 0
    own_impact_expired: int = 0
    book_market: str = ""
    """The exchange market whose book memory the ``book_levels_*`` counts
    are read from. The engine shares one memory per market, so these are
    the market's counts, not the route's: two routes on one market report
    the same figures, and totals must count each market once."""
    book_levels_gone: int = 0
    book_levels_refilled: int = 0
    book_levels_expired_unchanged: int = 0
    book_levels_relocated: int = 0
    book_level_moves: int = 0
    """Times the relocated levels were found again, every move counted:
    one order followed along a re-quoted grid is one level and many moves."""
    conditional_drift_draws: int = 0
    thin_drift_draws: int = 0
    """Of the conditional draws, those charged the most adverse of fewer
    than MIN_SAMPLES own follow-ups rather than a bootstrap."""
    pooled_drift_draws: int = 0
    """Draws from every route's follow-ups, for want of the route's own."""
    adverse_drift_draws: int = 0
    """Unconditional moves charged whole against the trade, for want of any
    follow-ups at all. The coin flip these replaced is gone."""
    conditional_drift_samples: int = 0
    gas_source: str = "table"
    """Where the route's gas figure came from: ``chain`` (read from
    ``eth_gasPrice`` during the run), ``table`` (``CHAIN_GAS_USD``, because
    the read failed or was off) or ``config`` (``fees.gas_overrides``)."""
    followup_observations: int = 0
    typical_closing_bps: float = 0.0
    rotations_refused: int = 0
    rotations_unearned: int = 0
    declined_transfers_suspended: int = 0
    travel_cost_usd: float = 0.0
    flat_fee_profit_usd: float = 0.0
    """Profit with every CEX leg at the flat schedule: the pre-audit figure."""
    own_impact_cost_usd: float = 0.0
    drift_usd: float = 0.0
    drift_capped_usd: float = 0.0
    costs: CostLedger = field(default_factory=CostLedger)

    @property
    def is_tradeable(self) -> bool:
        """Whether this route could ever have booked a trade.

        A pool the chain reader cannot answer is screened every cycle and
        confirmed never, so it accumulates edge samples and books nothing.
        Over 24 hours CVX did exactly that and ranked *first*, on a Curve
        pool that exposes coins()/balances() rather than getReserves(); T
        and SKY did the same, SKY showing a 414.8 bps edge it had no way to
        act on. A ranking is a list of things to go and trade, so a route
        that cannot trade does not belong at the top of it.

        Judged on observed confirmations rather than on a chain allowlist,
        because the reason a pool is unreadable varies -- V4's singleton,
        Curve's interface, a chain with no reader -- and the consequence
        does not.
        """
        if self.ticks <= 0:
            return True
        return self.chain_confirmed_cycles > 0 or self.trades > 0

    @property
    def headroom_bps(self) -> float:
        """How far the typical good gap clears the cost of capturing it."""
        return self.edge_p90_bps - self.breakeven_bps

    @property
    def net_headroom_bps(self) -> float:
        """Headroom less the route's own typical in-flight reversal.

        Screen edges are measured before the transaction flies; the engine
        charges its own trades the move toward closing that follows an open
        gap, and so must any structural figure built from those edges. AKE
        showed 19.3 bps of headroom and a typical close of about 100 bps:
        ranked on headroom alone it came first on $75.42/hr 'sustainable'
        while every trade it made lost. A route whose follow-ups widen gets
        no credit for it, as in the draw.
        """
        return self.headroom_bps - max(0.0, self.typical_closing_bps)

    def sustainable_usd_per_hour(self, config: Config, duration_hours: float) -> float:
        """Hourly profit the venues could actually support, not just offer.

        Two ceilings bind and the lower one wins:

        *Participation* -- a share of the flow that genuinely passes through
        the slower venue.  This is the ceiling ``projected_usd_per_hour``
        misses, and missing it is how a run once booked 556% of a market's
        contemporaneous volume in one direction and called it profit.

        *Opportunity* -- how often a gap actually appeared, times the size
        the books could absorb at that moment.  No amount of available flow
        helps if the gap is not there.

        This is the number that answers "is this token worth trading", as
        opposed to "did this token show a gap".  The margin is the headroom
        net of the route's typical in-flight reversal (``net_headroom_bps``).
        """
        headroom = max(0.0, self.net_headroom_bps)
        if headroom <= 0 or duration_hours <= 0 or self.ticks == 0:
            return 0.0

        volumes = [
            value
            for value in (self.route.cex_volume_24h_usd, self.route.pool.volume_24h_usd)
            if value > 0
        ]
        participation_per_hour = (
            min(volumes) / 24.0 * config.capital.max_participation_rate
            if volumes and config.capital.max_participation_rate > 0
            else float("inf")
        )

        opportunities_per_hour = self.opportunity_rate * self.ticks / duration_hours
        opportunity_per_hour = opportunities_per_hour * self.capacity_usd

        tradeable_per_hour = min(participation_per_hour, opportunity_per_hour)
        return tradeable_per_hour * headroom / 10_000.0

    @property
    def win_rate(self) -> float:
        if self.trades == 0:
            return 0.0
        return self.winning_trades / self.trades

    def as_dict(self) -> dict:
        return {
            **self.route.as_dict(),
            "trades": self.trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "win_rate": round(self.win_rate, 4),
            "profit_usd": round(self.profit_usd, 4),
            "gross_profit_usd": round(self.gross_profit_usd, 4),
            "net_profit_usd": round(self.profit_usd, 4),
            "notional_usd": round(self.notional_usd, 2),
            "avg_realised_spread_bps": round(self.realised_spread_bps, 2),
            "breakeven_bps": round(self.breakeven_bps, 2),
            "edge_mean_bps": round(self.edge_mean_bps, 2),
            "edge_p90_bps": round(self.edge_p90_bps, 2),
            "edge_max_bps": round(self.edge_max_bps, 2),
            "headroom_bps": round(self.headroom_bps, 2),
            "net_headroom_bps": round(self.net_headroom_bps, 2),
            "opportunity_rate": round(self.opportunity_rate, 4),
            "capacity_usd": round(self.capacity_usd, 2),
            "cex_depth_bid_usd": _rounded(self.cex_depth_bid_usd),
            "cex_depth_ask_usd": _rounded(self.cex_depth_ask_usd),
            "max_notional_usd": (
                None if self.max_notional_usd is None
                else round(self.max_notional_usd, 2)
            ),
            "ticks": self.ticks,
            "quotes_placed": self.quotes_placed,
            "requotes": self.requotes,
            "aborted_cycles": self.aborted_cycles,
            "declined_below_floor": self.declined_below_floor,
            "sent_below_floor": self.sent_below_floor,
            "rotations": self.rotations,
            "rejected_reference_mismatch": self.rejected_reference_mismatch,
            "rejected_implausible_edge": self.rejected_implausible_edge,
            "rejected_stale_repeat": self.rejected_stale_repeat,
            "rejected_stale_pool": self.rejected_stale_pool,
            "declined_unproven_edge": self.declined_unproven_edge,
            "declined_uneconomic_size": self.declined_uneconomic_size,
            "declined_unprofitable_taker": self.declined_unprofitable_taker,
            "declined_no_own_followup": self.declined_no_own_followup,
            "no_gap_cycles": self.no_gap_cycles,
            "chain_confirmed_cycles": self.chain_confirmed_cycles,
            "is_tradeable": self.is_tradeable,
            "rejected_turnover": self.rejected_turnover,
            "rejected_implausible_outcome": self.rejected_implausible_outcome,
            "declined_participation": self.declined_participation,
            "trimmed_to_participation": self.trimmed_to_participation,
            "declined_shallow_pool": self.declined_shallow_pool,
            "trimmed_to_depth": self.trimmed_to_depth,
            "declined_no_inventory": self.declined_no_inventory,
            "drifted_trades": self.drifted_trades,
            "undrifted_trades": self.undrifted_trades,
            "drift_cost_usd": round(self.drift_cost_usd, 6),
            "drift_gain_usd": round(self.drift_gain_usd, 6),
            "drift_gain_capped": self.drift_gain_capped,
            "drift_gain_capped_usd": round(self.drift_gain_capped_usd, 6),
            "taker_executions": self.taker_executions,
            "maker_fills": self.fills,
            "declined_book_unchanged": self.declined_book_unchanged,
            "declined_book_consumed": self.declined_book_consumed,
            "book_trim_usd": round(self.book_trim_usd, 2),
            "impacted_trades": self.impacted_trades,
            "impacted_cycles": self.impacted_cycles,
            "own_impact_reconciled": self.own_impact_reconciled,
            "own_impact_expired": self.own_impact_expired,
            "book_market": self.book_market,
            "book_levels_gone": self.book_levels_gone,
            "book_levels_refilled": self.book_levels_refilled,
            "book_levels_expired_unchanged": self.book_levels_expired_unchanged,
            "book_levels_relocated": self.book_levels_relocated,
            "book_level_moves": self.book_level_moves,
            "conditional_drift_draws": self.conditional_drift_draws,
            "thin_drift_draws": self.thin_drift_draws,
            "pooled_drift_draws": self.pooled_drift_draws,
            "adverse_drift_draws": self.adverse_drift_draws,
            "conditional_drift_samples": self.conditional_drift_samples,
            "gas_source": self.gas_source,
            "followup_observations": self.followup_observations,
            "typical_closing_bps": round(self.typical_closing_bps, 3),
            "rotations_refused": self.rotations_refused,
            "rotations_unearned": self.rotations_unearned,
            "declined_transfers_suspended": self.declined_transfers_suspended,
            "travel_cost_usd": round(self.travel_cost_usd, 4),
            "flat_fee_profit_usd": round(self.flat_fee_profit_usd, 4),
            "own_impact_cost_usd": round(self.own_impact_cost_usd, 4),
            "drift_usd": round(self.drift_usd, 4),
            "drift_capped_usd": round(self.drift_capped_usd, 4),
            "costs": self.costs.as_dict(),
        }


@dataclass
class TokenSummary:
    """Every route for one token, rolled up and scored."""

    token: str
    routes: list[RouteSummary] = field(default_factory=list)
    duration_hours: float = 0.0
    capital_usd: float = 0.0
    config: Config | None = None

    @property
    def trades(self) -> int:
        return sum(route.trades for route in self.routes)

    @property
    def winning_trades(self) -> int:
        return sum(route.winning_trades for route in self.routes)

    @property
    def losing_trades(self) -> int:
        return sum(route.losing_trades for route in self.routes)

    @property
    def profit_usd(self) -> float:
        """Net of inventory transfers, like every profit the ranking uses."""
        return sum(route.profit_usd for route in self.routes)

    @property
    def gross_profit_usd(self) -> float:
        return sum(route.gross_profit_usd for route in self.routes)

    @property
    def volume_usd(self) -> float:
        return sum(route.notional_usd for route in self.routes)

    @property
    def flat_fee_profit_usd(self) -> float:
        return sum(route.flat_fee_profit_usd for route in self.routes)

    @property
    def own_impact_cost_usd(self) -> float:
        return sum(route.own_impact_cost_usd for route in self.routes)

    @property
    def drift_usd(self) -> float:
        return sum(route.drift_usd for route in self.routes)

    @property
    def drift_capped_usd(self) -> float:
        return sum(route.drift_capped_usd for route in self.routes)

    @property
    def travel_cost_usd(self) -> float:
        return sum(route.travel_cost_usd for route in self.routes)

    @property
    def declined_book_consumed(self) -> int:
        return sum(route.declined_book_consumed for route in self.routes)

    @property
    def conditional_drift_draws(self) -> int:
        return sum(route.conditional_drift_draws for route in self.routes)

    @property
    def pooled_drift_draws(self) -> int:
        return sum(route.pooled_drift_draws for route in self.routes)

    @property
    def conditional_drift_samples(self) -> int:
        """Open-gap follow-ups the token's routes collected of their own."""
        return sum(route.conditional_drift_samples for route in self.routes)

    @property
    def adverse_drift_draws(self) -> int:
        return sum(route.adverse_drift_draws for route in self.routes)

    @property
    def win_rate(self) -> float:
        if self.trades == 0:
            return 0.0
        return self.winning_trades / self.trades

    @property
    def best_route(self) -> RouteSummary | None:
        if not self.routes:
            return None
        return max(
            self.routes,
            key=lambda route: (route.profit_usd, route.headroom_bps),
        )

    @property
    def strategies(self) -> str:
        kinds = {route.route.strategy for route in self.routes}
        if kinds == {Strategy.TWO_POINT}:
            return "two_point"
        if kinds == {Strategy.TRIANGULAR}:
            return "triangular"
        return "both"

    @property
    def breakeven_bps(self) -> float:
        """Cheapest route's break-even: the best cost structure available."""
        if not self.routes:
            return float("inf")
        return min(route.breakeven_bps for route in self.routes)

    @property
    def edge_p90_bps(self) -> float:
        return max((route.edge_p90_bps for route in self.routes), default=0.0)

    @property
    def edge_max_bps(self) -> float:
        return max((route.edge_max_bps for route in self.routes), default=0.0)

    @property
    def headroom_bps(self) -> float:
        return max((route.headroom_bps for route in self.routes), default=0.0)

    @property
    def net_headroom_bps(self) -> float:
        """Best route's headroom after its typical in-flight reversal."""
        return max((route.net_headroom_bps for route in self.routes), default=0.0)

    @property
    def opportunity_rate(self) -> float:
        return max((route.opportunity_rate for route in self.routes), default=0.0)

    @property
    def capacity_usd(self) -> float:
        return max((route.capacity_usd for route in self.routes), default=0.0)

    @property
    def realised_usd_per_hour(self) -> float:
        if self.duration_hours <= 0:
            return 0.0
        return self.profit_usd / self.duration_hours

    @property
    def projected_usd_per_hour(self) -> float:
        """Structural estimate of hourly profit, independent of fills.

        Opportunity frequency times the size the venues can absorb times the
        margin left after costs.  It answers "if the observed gaps had been
        traded every time they appeared, what would that be worth per hour?"
        """
        best = self.best_route
        if best is None or self.duration_hours <= 0:
            return 0.0
        headroom = max(0.0, self.net_headroom_bps)
        if headroom <= 0 or best.ticks == 0:
            return 0.0
        opportunities = best.opportunity_rate * best.ticks
        per_hour = opportunities / self.duration_hours
        return per_hour * self.capacity_usd * headroom / 10_000.0

    @property
    def sustainable_usd_per_hour(self) -> float:
        """Best route's participation-limited hourly profit.

        Unlike ``projected_usd_per_hour`` this respects the flow the venues
        actually carry, so a wide gap on a market that trades $100k a day
        cannot be extrapolated into a business.
        """
        if self.config is None:
            return 0.0
        return max(
            (
                route.sustainable_usd_per_hour(self.config, self.duration_hours)
                for route in self.routes
            ),
            default=0.0,
        )

    @property
    def capital_per_route_usd(self) -> float:
        return self.capital_usd / max(1, len(self.routes))

    @property
    def roi(self) -> float:
        """Net profit over the capital all of this token's routes hold."""
        return return_on_investment(self.profit_usd, self.capital_usd)

    @property
    def monthly_roi(self) -> float:
        return monthly_equivalent(self.roi, self.duration_hours / 24.0)

    @property
    def is_tradeable(self) -> bool:
        """Whether any of this token's routes can actually be acted on."""
        return any(route.is_tradeable for route in self.routes)

    @property
    def is_viable(self) -> bool:
        """Whether the structural case for this token holds at all.

        Requires a positive margin over costs and over the route's typical
        in-flight reversal, a gap that appeared more than once, enough depth
        to clear the minimum trade size, a gap that does close, and a pool
        we can actually confirm before trading it.
        """
        return (
            self.net_headroom_bps > 0
            and self.opportunity_rate > 0
            and self.capacity_usd > 0
            and not self.gap_never_closes
            and self.is_tradeable
        )

    @property
    def gap_never_closes(self) -> bool:
        """A gap present in almost every cycle is a price difference, not an edge.

        Real dislocations open and close: competing arbitrage, our own
        trading, and ordinary flow all push the venues back together, which
        is why AERO showed a gap in 39% of cycles and VIRTUAL in 68%.  One
        that clears cost in essentially every observation is not being
        competed away, and the reason is almost always that it cannot be --
        a transfer tax, a broken transfer path, or a token that is not
        really the same asset on both venues.

        GIGGLE cleared cost in 100% of 4,318 cycles and ranked first with a
        score of 1326, thirteen times the runner-up, on $168.26 that a 5%
        transfer tax made unrealisable.  The metric that should have raised
        the alarm was instead the one driving the ranking.

        Frequency alone over-fires, though.  On its first live outing this
        excluded TUT, whose gap was present in every cycle at 90 bps against
        a 55 bps break-even -- a small steady edge on a cheap chain, not an
        unreachable price, and confirmed tax-free with a gap that had since
        flipped sign.  So the gap must also be large *relative to cost*:
        GIGGLE sat at 5.8x its break-even, TUT at 1.65x.
        """
        best = self.best_route
        if best is None or best.ticks <= 100:
            return False
        if best.opportunity_rate < PERSISTENT_GAP_RATE:
            return False
        if best.breakeven_bps <= 0:
            return False
        return best.edge_mean_bps >= best.breakeven_bps * PERSISTENT_GAP_MULTIPLE

    def score(self) -> float:
        """Composite suitability score, higher is better.

        Realised profit dominates when the run produced trades, because it is
        a measurement rather than a projection.  The structural term carries
        the ranking when the window was too short for fills to land, and the
        capacity term breaks ties toward tokens that can absorb real size --
        a 200 bps gap on $40 of depth is not a business.
        """
        if self.gap_never_closes:
            # Not merely unscored: ranking it at all would put a structural
            # price difference at the top of a list of things to trade.
            return 0.0
        if not self.is_tradeable:
            # An unconfirmable pool books nothing however wide its gap.
            # CVX ranked first over 24 hours on exactly this.
            return 0.0
        if not self.is_viable and self.profit_usd <= 0:
            return 0.0
        # A measured loss counts as one. Clamping it to zero ranked AKE
        # (-$5.50, every trade lost) first on its structural term alone.
        realised = self.realised_usd_per_hour
        # The structural term must be the participation-limited one. Using
        # the unconstrained projection put ETHFI top of a thirty-minute run
        # at a score of 895 on zero trades, claiming $1,377/hr from a pool
        # turning over $143k a day -- while its own sustainable figure said
        # $4.01. A ranking is a list of things to go and trade, so the
        # number in it has to be one the venues could actually supply.
        structural = max(0.0, self.sustainable_usd_per_hour)
        capacity_weight = min(
            1.0, self.capacity_usd / max(1.0, self.capital_per_route_usd)
        )
        return (2.0 * realised + structural) * (0.5 + 0.5 * capacity_weight)

    def as_dict(self) -> dict:
        best = self.best_route
        return {
            "token": self.token,
            "score": round(self.score(), 4),
            "viable": self.is_viable,
            "tradeable": self.is_tradeable,
            "strategies": self.strategies,
            "routes": len(self.routes),
            "trades": self.trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "win_rate": round(self.win_rate, 4),
            "profit_usd": round(self.profit_usd, 4),
            "gross_profit_usd": round(self.gross_profit_usd, 4),
            "travel_cost_usd": round(self.travel_cost_usd, 4),
            "net_profit_usd": round(self.profit_usd, 4),
            "volume_usd": round(self.volume_usd, 2),
            "capital_usd": round(self.capital_usd, 2),
            "roi": round(self.roi, 6),
            "monthly_roi": round(self.monthly_roi, 6),
            "realised_usd_per_hour": round(self.realised_usd_per_hour, 4),
            "projected_usd_per_hour": round(self.projected_usd_per_hour, 4),
            "sustainable_usd_per_hour": round(self.sustainable_usd_per_hour, 4),
            "breakeven_bps": round(self.breakeven_bps, 2),
            "edge_p90_bps": round(self.edge_p90_bps, 2),
            "edge_max_bps": round(self.edge_max_bps, 2),
            "headroom_bps": round(self.headroom_bps, 2),
            "net_headroom_bps": round(self.net_headroom_bps, 2),
            "opportunity_rate": round(self.opportunity_rate, 4),
            "capacity_usd": round(self.capacity_usd, 2),
            "best_route": best.as_dict() if best else None,
            "all_routes": [route.as_dict() for route in self.routes],
        }


@dataclass
class RunSummary:
    """The complete result set for one run."""

    tokens: list[TokenSummary]
    config: Config
    duration_seconds: float
    tick_count: int
    discovery: dict = field(default_factory=dict)
    confirmation: dict = field(default_factory=dict)
    book_markets: dict[str, dict[str, int]] = field(default_factory=dict)
    """Per exchange market, what the levels our fills took did next:
    ``gone``, ``refilled``, ``held`` unchanged, ``relocated`` (each a
    count of levels we took), and ``moves`` (every time a relocated level
    was found again). Read once
    per market from the memories the routes share, token and bridge books
    alike, because the per-route figures repeat the market's."""

    def book_level_totals(self) -> dict[str, int]:
        """The run's book-memory counts, each market counted once.

        Summed over routes, a market shared by a triangular and a two-point
        route was counted twice. Summaries built without ``book_markets``
        (a report rebuilt from a saved run) fall back to the routes, one
        figure per ``book_market``.
        """
        keys = ("gone", "refilled", "held", "relocated", "moves")
        totals = dict.fromkeys(keys, 0)
        if self.book_markets:
            for counts in self.book_markets.values():
                for key in keys:
                    totals[key] += counts.get(key, 0)
            return totals
        per_market: dict[str, tuple[int, ...]] = {}
        for token in self.tokens:
            for index, route in enumerate(token.routes):
                market = route.book_market or f"{token.token}#{index}"
                counts = (
                    route.book_levels_gone,
                    route.book_levels_refilled,
                    route.book_levels_expired_unchanged,
                    route.book_levels_relocated,
                    route.book_level_moves,
                )
                per_market[market] = tuple(
                    map(max, per_market.get(market, counts), counts)
                )
        for counts in per_market.values():
            for key, value in zip(keys, counts):
                totals[key] += value
        return totals

    @property
    def total_profit_usd(self) -> float:
        """Net: trade profit less the inventory transfers that enabled it."""
        return sum(token.profit_usd for token in self.tokens)

    @property
    def total_gross_profit_usd(self) -> float:
        return sum(token.gross_profit_usd for token in self.tokens)

    @property
    def total_travel_cost_usd(self) -> float:
        return sum(token.travel_cost_usd for token in self.tokens)

    @property
    def total_trades(self) -> int:
        return sum(token.trades for token in self.tokens)

    @property
    def viable_tokens(self) -> list[TokenSummary]:
        return [token for token in self.tokens if token.is_viable]

    def ranked(self, limit: int | None = None) -> list[TokenSummary]:
        ordered = sorted(
            self.tokens,
            key=lambda token: (token.score(), token.profit_usd),
            reverse=True,
        )
        return ordered[:limit] if limit else ordered

    def as_dict(self) -> dict:
        return {
            "generated_at": __import__("datetime").datetime.now().isoformat(
                timespec="seconds"
            ),
            "duration_seconds": round(self.duration_seconds, 1),
            "ticks": self.tick_count,
            "capital_usd": self.config.capital.total_usd,
            "total_profit_usd": round(self.total_profit_usd, 4),
            "gross_profit_usd": round(self.total_gross_profit_usd, 4),
            "travel_cost_usd": round(self.total_travel_cost_usd, 4),
            "net_profit_usd": round(self.total_profit_usd, 4),
            "total_trades": self.total_trades,
            "tokens_analysed": len(self.tokens),
            "tokens_viable": len(self.viable_tokens),
            "discovery": self.discovery,
            "chain_confirmation": self.confirmation,
            "book_levels": self.book_level_totals(),
            "book_markets": self.book_markets,
            "config": self.config.as_dict(),
            "tokens": [token.as_dict() for token in self.ranked()],
        }


def summarise(
    result: SimulationResult, config: Config, discovery: dict | None = None
) -> RunSummary:
    """Roll a simulation up into per-token summaries."""
    duration_hours = max(result.duration_seconds, 1e-9) / 3600.0
    by_token: dict[str, TokenSummary] = {}

    for bot in result.bots.values():
        summary = _summarise_route(bot, config)
        token = by_token.setdefault(
            bot.route.token_symbol,
            TokenSummary(
                token=bot.route.token_symbol,
                duration_hours=duration_hours,
                config=config,
            ),
        )
        token.routes.append(summary)
    # Each route holds its own capital, so a token traded on three routes
    # earned its profit on three routes' worth: ROI on one route's capital
    # overstated it by the route count (TWT, FLOKI, MARSCOIN, TOKEN and UNI
    # each had two or three routes in runs/real1).
    for token in by_token.values():
        token.capital_usd = config.capital.total_usd * len(token.routes)

    return RunSummary(
        tokens=list(by_token.values()),
        config=config,
        duration_seconds=result.duration_seconds,
        tick_count=len(result.ticks),
        discovery=discovery or {},
        book_markets=_book_markets(result.bots.values()),
    )


def _book_markets(bots) -> dict[str, dict[str, int]]:
    """Each book memory's counts once, by market.

    The engine hands every route on a market the same memory, so reading
    it through each route would count it once per route. A bot built on
    its own holds a private memory; two of those on one market are two
    memories, and both are added.
    """
    seen: set[int] = set()
    markets: dict[str, dict[str, int]] = {}
    for bot in bots:
        for symbol, memory in (getattr(bot, "book_memories", None) or {}).items():
            if id(memory) in seen:
                continue
            seen.add(id(memory))
            counts = markets.setdefault(
                symbol, {"gone": 0, "refilled": 0, "held": 0, "relocated": 0, "moves": 0}
            )
            counts["gone"] += memory.gone
            counts["refilled"] += memory.refilled
            counts["held"] += memory.held_unchanged
            counts["relocated"] += memory.relocated
            counts["moves"] += getattr(memory, "relocation_hops", 0)
    return {
        symbol: counts
        for symbol, counts in sorted(markets.items())
        if any(counts.values())
    }


def _summarise_route(bot: RouteBot, config: Config) -> RouteSummary:
    """Collapse one bot's history into a route summary."""
    route = bot.route
    summary = RouteSummary(route=route)
    summary.ticks = bot.stats.ticks
    summary.quotes_placed = bot.stats.quotes_placed
    summary.requotes = bot.stats.requotes
    summary.aborted_cycles = bot.stats.aborted_cycles
    summary.declined_below_floor = bot.stats.declined_below_floor
    summary.sent_below_floor = getattr(bot.stats, "sent_below_floor", 0)
    summary.rotations = bot.stats.rotations
    summary.rejected_reference_mismatch = bot.stats.rejected_reference_mismatch
    summary.rejected_implausible_edge = bot.stats.rejected_implausible_edge
    summary.rejected_stale_repeat = bot.stats.rejected_stale_repeat
    summary.rejected_stale_pool = bot.stats.rejected_stale_pool
    summary.declined_unproven_edge = bot.stats.declined_unproven_edge
    summary.declined_uneconomic_size = bot.stats.declined_uneconomic_size
    summary.declined_unprofitable_taker = bot.stats.declined_unprofitable_taker
    summary.declined_no_own_followup = bot.stats.declined_no_own_followup
    summary.no_gap_cycles = bot.stats.no_gap_cycles
    summary.chain_confirmed_cycles = bot.stats.chain_confirmed_cycles
    summary.rejected_turnover = bot.stats.rejected_turnover
    summary.rejected_implausible_outcome = bot.stats.rejected_implausible_outcome
    summary.declined_participation = bot.stats.declined_participation
    summary.trimmed_to_participation = bot.stats.trimmed_to_participation
    summary.declined_shallow_pool = bot.stats.declined_shallow_pool
    summary.trimmed_to_depth = bot.stats.trimmed_to_depth
    summary.declined_no_inventory = bot.stats.declined_no_inventory
    summary.drifted_trades = bot.stats.drifted_trades
    summary.undrifted_trades = bot.stats.undrifted_trades
    summary.drift_cost_usd = bot.stats.drift_cost_usd
    summary.drift_gain_usd = bot.stats.drift_gain_usd
    summary.drift_gain_capped = bot.stats.drift_gain_capped
    summary.drift_gain_capped_usd = bot.stats.drift_gain_capped_usd
    summary.taker_executions = bot.stats.taker_executions
    summary.fills = bot.stats.fills
    summary.declined_book_unchanged = bot.stats.declined_book_unchanged
    summary.declined_book_consumed = bot.stats.declined_book_consumed
    summary.book_trim_usd = bot.stats.book_trim_usd
    summary.impacted_trades = bot.stats.impacted_trades
    summary.impacted_cycles = bot.stats.impacted_cycles
    summary.own_impact_reconciled = bot.stats.own_impact_reconciled
    summary.own_impact_expired = bot.stats.own_impact_expired
    summary.book_market = route.cex_symbol
    summary.book_levels_gone = bot.book_memory.gone
    summary.book_levels_refilled = bot.book_memory.refilled
    summary.book_levels_expired_unchanged = bot.book_memory.held_unchanged
    summary.book_levels_relocated = bot.book_memory.relocated
    summary.book_level_moves = bot.book_memory.relocation_hops
    summary.conditional_drift_draws = bot.drift.conditional_draws
    summary.thin_drift_draws = bot.drift.thin_draws
    summary.pooled_drift_draws = bot.drift.pooled_draws
    summary.adverse_drift_draws = bot.drift.adverse_draws
    summary.conditional_drift_samples = bot.drift.conditional_count
    summary.gas_source = bot.gas_source
    summary.followup_observations = bot.stats.followup_observations
    summary.typical_closing_bps = bot.drift.typical_closing_bps()
    summary.rotations_refused = bot.stats.rotations_refused
    summary.rotations_unearned = bot.stats.rotations_unearned
    summary.declined_transfers_suspended = bot.stats.declined_transfers_suspended
    summary.travel_cost_usd = bot.stats.travel_cost_usd
    summary.costs = bot.ledger

    nominal = config.capital.resolved_max_trade_usd()
    # Break-even is quoted at the size this route actually trades; capacity
    # stays on the nominal size, since it answers "how much would the venues
    # absorb", not "how much did we send".
    summary.breakeven_bps = _route_breakeven(
        bot, config, _reference_notional(bot, nominal)
    )
    summary.capacity_usd = _route_capacity(bot, config, nominal)
    if bot.last_book is not None:
        summary.cex_depth_bid_usd, summary.cex_depth_ask_usd = cex_depth_caps_usd(
            bot.last_book, config.strategy.max_cex_slippage
        )
    summary.max_notional_usd = bot.route.max_notional_usd

    # Implausible readings are excluded here exactly as they are excluded
    # from trading, so a bad snapshot cannot inflate the structural score of
    # a token it was never allowed to trade.
    ceiling = config.strategy.max_tradeable_edge_bps
    edges = [edge for edge in bot.spread_samples if -1e6 < edge <= ceiling]
    if edges:
        summary.edge_mean_bps = statistics.fmean(edges)
        summary.edge_max_bps = max(edges)
        summary.edge_p90_bps = _percentile(edges, 0.90)
        summary.opportunity_rate = sum(
            1 for edge in edges if edge >= summary.breakeven_bps
        ) / len(edges)

    _fold_trades(summary, bot.trades)
    # Withdrawal fees and deposit gas are paid out of the route's profit
    # (the bot's own realised figure already carries them); a report that
    # summed the trades alone called $69.68 net where $29.92 was.
    summary.profit_usd = summary.gross_profit_usd - summary.travel_cost_usd
    return summary


def _fold_trades(summary: RouteSummary, trades: list[TradeRecord]) -> None:
    if not trades:
        return
    summary.trades = len(trades)
    summary.gross_profit_usd = sum(trade.profit_usd for trade in trades)
    summary.notional_usd = sum(trade.notional_usd for trade in trades)
    summary.flat_fee_profit_usd = sum(
        trade.counterfactual.get("flat_fee_profit_usd", trade.profit_usd)
        for trade in trades
    )
    summary.own_impact_cost_usd = sum(
        trade.counterfactual.get("own_impact_cost_usd", 0.0) for trade in trades
    )
    summary.drift_usd = sum(trade.counterfactual.get("drift_usd", 0.0) for trade in trades)
    summary.drift_capped_usd = sum(
        trade.counterfactual.get("drift_capped_usd", 0.0) for trade in trades
    )
    summary.winning_trades = sum(1 for trade in trades if trade.profit_usd > 0)
    summary.losing_trades = sum(1 for trade in trades if trade.profit_usd < 0)
    summary.realised_spread_bps = statistics.fmean(
        trade.realised_spread_bps for trade in trades
    )


def _route_breakeven(bot: RouteBot, config: Config, notional: float) -> float:
    """Break-even spread at the route's nominal trade size."""
    from ..core.amm import Side, slippage_exact

    pool = bot.route.pool.to_pool()
    price = bot.route.pool.price_usd or 1.0
    token_quantity = notional / price if price > 0 else 0.0
    dex_slippage = (
        slippage_exact(pool, token_quantity, Side.SELL_BASE)
        if token_quantity > 0
        else 0.0
    )
    cex_slippage = 0.0
    if bot.last_book is not None and bot.route.strategy is Strategy.TRIANGULAR:
        probe = bot.last_book.sell_base(token_quantity)
        if not probe.is_empty:
            cex_slippage = abs(probe.slippage)
    return breakeven_spread_bps(
        bot.route,
        config,
        notional,
        dex_slippage,
        cex_slippage,
        style="taker" if config.strategy.taker_only else "maker",
    )


def _reference_notional(bot: RouteBot, nominal: float) -> float:
    """The trade size break-even should be quoted at.

    Gas is fixed, so cost in basis points depends entirely on size, and a
    break-even computed at the nominal $300 is not comparable to trades that
    happened at $87.  BNKR reported a break-even of 182.7 bps and a headroom
    of -119.6 while trading 23 times at a median realised 42.7 bps: the
    figure was right for $300 and meaningless for what it did.  Seven of the
    twelve tokens that traded showed negative headroom for this reason
    alone.

    The median is used rather than the mean so one unusually large or small
    clip does not move the number the whole column is read against.
    """
    sizes = [
        trade.notional_usd for trade in bot.trades if trade.notional_usd > 0
    ]
    if not sizes:
        return nominal
    return statistics.median(sizes)


def _route_capacity(bot: RouteBot, config: Config, notional: float) -> float:
    """Largest trade the venues absorb inside the slippage budget.

    The exchange term is the depth of the side this route's cycles walk,
    measured from that side's touch: the asks where it buys at the
    exchange, the bids where it sells. Depth from the mid, on the thinner
    side, read $0 on every book wider than twice the budget, so POP showed
    CAP$ 0 in runs/real1 on a book the analyser traded 29 times.
    """
    from ..sim.quoting import dex_depth_cap_usd

    pool = bot.route.pool.to_pool()
    price = bot.route.pool.price_usd or 1.0
    dex_cap = dex_depth_cap_usd(pool, price, config.strategy.max_dex_slippage)
    if bot.last_book is None:
        return min(notional, dex_cap)
    bid_cap, ask_cap = cex_depth_caps_usd(
        bot.last_book, config.strategy.max_cex_slippage
    )
    side = _walked_side(bot)
    if side == "bid":
        cex_cap = bid_cap
    elif side == "ask":
        cex_cap = ask_cap
    else:
        cex_cap = max(bid_cap, ask_cap)
    return min(notional, dex_cap, cex_cap)


def _walked_side(bot: RouteBot) -> str | None:
    """Which side of our quote this route's cycles take.

    The side most of its trades took (``bid`` buys at the exchange, ``ask``
    sells there; a taker trade records its direction instead), else the
    direction of the last edge it screened (``screen_direction``, not the
    drift model's ``gap_direction``, which evaluation resets); ``None`` when
    neither says, and the deeper side is then the capacity.
    """
    buys = {"bid", Direction.BUY_CEX_SELL_DEX.value}
    sells = {"ask", Direction.BUY_DEX_SELL_CEX.value}
    bids = sum(1 for trade in bot.trades if trade.side in buys)
    asks = sum(1 for trade in bot.trades if trade.side in sells)
    if bids != asks:
        return "bid" if bids > asks else "ask"
    direction = getattr(bot, "screen_direction", 0)
    if direction > 0:
        return "ask"
    if direction < 0:
        return "bid"
    return None


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _percentile(values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile; stable for very small samples."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = fraction * (len(ordered) - 1)
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight
