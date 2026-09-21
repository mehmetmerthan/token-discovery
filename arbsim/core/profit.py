"""Profit accounting for an arbitrage trade.

Implements Eq. (8) of Schwertfeger & Vogt (2026)::

    pi = (rho - c_trade - dp_DEX - dp_CEX) * x - F_transaction      (8)
         \\_________________________________/
                   realised spread

``rho`` is the configured cross-exchange spread, ``c_trade`` the variable
cost of Eq. (6)/(7), and ``dp_DEX``/``dp_CEX`` the price drift at each venue
between quotation and execution.  Those two drift terms are what separates
practical arbitrage from a back-test: a back-test implicitly sets both to
zero by assuming execution at observed prices.

Two views of the same trade are provided.  :func:`profit_from_spread` is the
paper's closed form, useful for sizing and for comparing against published
figures.  :class:`RoundTrip` is a leg-by-leg cash flow accumulator: it adds
up what actually entered and left the portfolio and is the authoritative
number, because it compounds fees and slippage in the order they occur
rather than summing them as independent bps terms.  The two agree to within
second-order terms, which the test suite pins down.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .costs import CostLedger, TradeCost, from_bps, to_bps


@dataclass(frozen=True)
class ProfitBreakdown:
    """Eq. (8) evaluated, with each term retained for reporting."""

    configured_spread_bps: float
    trade_cost_bps: float
    dex_drift_bps: float
    cex_drift_bps: float
    notional_usd: float
    transaction_fee_usd: float

    @property
    def realised_spread_bps(self) -> float:
        """The bracketed term of Eq. (8), in basis points."""
        return (
            self.configured_spread_bps
            - self.trade_cost_bps
            - self.dex_drift_bps
            - self.cex_drift_bps
        )

    @property
    def profit_usd(self) -> float:
        """``pi``: realised spread on the notional, less fixed gas."""
        return (
            from_bps(self.realised_spread_bps) * self.notional_usd
            - self.transaction_fee_usd
        )

    @property
    def net_spread_bps(self) -> float:
        """Realised spread after amortising gas over the notional."""
        if self.notional_usd <= 0:
            return 0.0
        return to_bps(self.profit_usd / self.notional_usd)

    @property
    def is_profitable(self) -> bool:
        return self.profit_usd > 0.0

    def as_dict(self) -> dict:
        return {
            "configured_spread_bps": round(self.configured_spread_bps, 4),
            "trade_cost_bps": round(self.trade_cost_bps, 4),
            "dex_drift_bps": round(self.dex_drift_bps, 4),
            "cex_drift_bps": round(self.cex_drift_bps, 4),
            "realised_spread_bps": round(self.realised_spread_bps, 4),
            "net_spread_bps": round(self.net_spread_bps, 4),
            "notional_usd": round(self.notional_usd, 4),
            "transaction_fee_usd": round(self.transaction_fee_usd, 6),
            "profit_usd": round(self.profit_usd, 6),
        }


def profit_from_spread(
    configured_spread_bps: float,
    trade_cost: TradeCost,
    notional_usd: float,
    dex_drift_bps: float = 0.0,
    cex_drift_bps: float = 0.0,
) -> ProfitBreakdown:
    """Evaluate Eq. (8) for a single trade."""
    return ProfitBreakdown(
        configured_spread_bps=configured_spread_bps,
        trade_cost_bps=trade_cost.total_bps,
        dex_drift_bps=dex_drift_bps,
        cex_drift_bps=cex_drift_bps,
        notional_usd=notional_usd,
        transaction_fee_usd=trade_cost.gas_usd,
    )


def minimum_profitable_notional(
    configured_spread_bps: float,
    trade_cost: TradeCost,
) -> float:
    """Smallest notional at which Eq. (8) turns positive.

    Solving ``pi > 0`` for ``x`` gives ``x > F_transaction / (rho - c_trade)``.
    Returns infinity when the spread does not cover variable costs at all, in
    which case no size can rescue the trade.  This is the formal version of
    the paper's warning that a low ``x`` on a high-gas chain is unprofitable
    regardless of spread.
    """
    margin_bps = configured_spread_bps - trade_cost.total_bps
    if margin_bps <= 0:
        return float("inf")
    if trade_cost.gas_usd <= 0:
        return 0.0
    return trade_cost.gas_usd / from_bps(margin_bps)


@dataclass
class RoundTrip:
    """Leg-by-leg cash-flow accumulator for one arbitrage cycle.

    Every leg reports what was paid and what was received in USD terms, so
    the closing balance is the realised profit with no bps approximation.
    Costs are simultaneously posted to a :class:`CostLedger` so that the
    aggregate report can attribute profit erosion to specific cost lines.
    """

    label: str = ""
    notional_usd: float = 0.0
    usd_out: float = 0.0
    usd_in: float = 0.0
    ledger: CostLedger = field(default_factory=CostLedger)
    legs: list[dict] = field(default_factory=list)
    aborted_reason: str = ""
    fills: list = field(default_factory=list)
    """Every CEX book walked by this cycle, as :class:`BookFill` entries.

    What a cycle took from a book is what the next cycle must not find
    there again; the bot records these into its book memory."""
    dex_swap: tuple | None = None
    """``(Side, amount_in)`` of the swap this cycle sent to the pool, in the
    pool's own units, so the bot can carry our price impact forward."""

    @property
    def profit_usd(self) -> float:
        return self.usd_in - self.usd_out

    @property
    def realised_spread_bps(self) -> float:
        """Profit as basis points of the cycle's notional."""
        if self.notional_usd <= 0:
            return 0.0
        return to_bps(self.profit_usd / self.notional_usd)

    @property
    def is_profitable(self) -> bool:
        return self.profit_usd > 0.0

    @property
    def aborted(self) -> bool:
        return bool(self.aborted_reason)

    def spend(self, amount_usd: float, leg: str, **detail) -> None:
        """Record USD leaving the portfolio."""
        self.usd_out += amount_usd
        self.legs.append({"leg": leg, "usd_out": amount_usd, **detail})

    def receive(self, amount_usd: float, leg: str, **detail) -> None:
        """Record USD entering the portfolio."""
        self.usd_in += amount_usd
        self.legs.append({"leg": leg, "usd_in": amount_usd, **detail})

    def abort(self, reason: str) -> RoundTrip:
        """Mark the cycle as not executable and return self."""
        self.aborted_reason = reason
        return self

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "notional_usd": round(self.notional_usd, 4),
            "usd_out": round(self.usd_out, 6),
            "usd_in": round(self.usd_in, 6),
            "profit_usd": round(self.profit_usd, 6),
            "realised_spread_bps": round(self.realised_spread_bps, 4),
            "aborted_reason": self.aborted_reason,
            "costs": self.ledger.as_dict(),
            "legs": self.legs,
        }


def return_on_investment(profit_usd: float, capital_usd: float) -> float:
    """Simple return on deployed capital, as a fraction."""
    if capital_usd <= 0:
        return 0.0
    return profit_usd / capital_usd


def annualise(period_return: float, period_days: float) -> float:
    """Scale a period return to a 365-day year by simple extrapolation.

    Deliberately linear rather than compounded: an arbitrage system's
    capacity is bounded by pool depth and order book depth, so compounding a
    short observation window would overstate what the strategy can absorb.
    The paper likewise reports plain period returns (e.g. 24.91% over 35
    days) without compounding them.
    """
    if period_days <= 0:
        return 0.0
    return period_return * (365.0 / period_days)


def monthly_equivalent(period_return: float, period_days: float) -> float:
    """Scale a period return to a 30-day month, the paper's reporting unit."""
    if period_days <= 0:
        return 0.0
    return period_return * (30.0 / period_days)
