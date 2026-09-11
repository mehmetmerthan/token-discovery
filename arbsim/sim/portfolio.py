"""Inventory tracking, quote sizing and liquidity rotation.

Each route is simulated against its *own* copy of the capital base, so the
question answered per token is "what would a system of this size, dedicated
to this token, have earned?".  That keeps routes comparable, which is what
token discovery needs; a shared-capital portfolio view is produced separately
by the reporting layer.

Inventory is split across four buckets, mirroring the exposure positions of
Table 2: the base token and the settlement asset, held at each of the two
venues.  Quote sizes are then the minimum over the buckets a given side
consumes, per Eq. (22)-(25).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..config import Config
from ..core.costs import CostLedger, travel_cost
from ..core.models import Route, Strategy

logger = logging.getLogger(__name__)


@dataclass
class Inventory:
    """Balances held for one route, valued in USD at each mark.

    ``cex_settlement`` is USDT held at the exchange.  ``dex_quote`` is the
    pool's quote asset held on-chain -- a stablecoin for a two-point route,
    the bridge asset for a triangular one.  ``cex_bridge`` is the bridge
    asset held at the exchange, which a triangular bid consumes when it sells
    the asset it is about to receive on-chain (Eq. 24, Eq. 37).
    """

    cex_settlement_usd: float = 0.0
    cex_token_usd: float = 0.0
    cex_bridge_usd: float = 0.0
    dex_token_usd: float = 0.0
    dex_quote_usd: float = 0.0

    @property
    def total_usd(self) -> float:
        return (
            self.cex_settlement_usd
            + self.cex_token_usd
            + self.cex_bridge_usd
            + self.dex_token_usd
            + self.dex_quote_usd
        )

    def as_dict(self) -> dict:
        return {
            "cex_settlement_usd": round(self.cex_settlement_usd, 2),
            "cex_token_usd": round(self.cex_token_usd, 2),
            "cex_bridge_usd": round(self.cex_bridge_usd, 2),
            "dex_token_usd": round(self.dex_token_usd, 2),
            "dex_quote_usd": round(self.dex_quote_usd, 2),
            "total_usd": round(self.total_usd, 2),
        }


def initial_inventory(route: Route, config: Config) -> Inventory:
    """Split the capital base across the buckets the route actually uses.

    Capital is divided evenly over the buckets a strategy consumes, so that
    neither side of the quote is starved at the start of a run.  A triangular
    route uses five buckets rather than four because it must also hold the
    bridge asset at the exchange.
    """
    capital = config.capital.total_usd
    cex_share = config.capital.cex_share
    cex_capital = capital * cex_share
    dex_capital = capital - cex_capital

    if route.strategy is Strategy.TWO_POINT:
        return Inventory(
            cex_settlement_usd=cex_capital / 2.0,
            cex_token_usd=cex_capital / 2.0,
            dex_token_usd=dex_capital / 2.0,
            dex_quote_usd=dex_capital / 2.0,
        )
    return Inventory(
        cex_settlement_usd=cex_capital / 3.0,
        cex_token_usd=cex_capital / 3.0,
        cex_bridge_usd=cex_capital / 3.0,
        dex_token_usd=dex_capital / 2.0,
        dex_quote_usd=dex_capital / 2.0,
    )


@dataclass
class QuoteSizes:
    """Bid and ask notionals, with the constraint that bound each."""

    bid_usd: float
    ask_usd: float
    bid_constraint: str
    ask_constraint: str

    @property
    def any_quotable(self) -> bool:
        return self.bid_usd > 0 or self.ask_usd > 0


def compute_quote_sizes(
    route: Route,
    inventory: Inventory,
    config: Config,
    dex_depth_cap_usd: float,
    cex_depth_cap_usd: float,
) -> QuoteSizes:
    """Eq. (22)-(25): size each quote against every balance it consumes.

    A *bid* buys the token at the CEX and sells it on the DEX, so it draws on
    exchange settlement funds and on-chain token inventory.  An *ask* sells
    the token at the CEX and buys it back on the DEX, drawing on exchange
    token inventory and on-chain quote inventory.  A triangular bid
    additionally consumes the bridge asset at the exchange, because the
    bridge received on-chain is sold immediately at the CEX (Eq. 37) and must
    already be there to settle.

    Two caps are applied beyond inventory: ``max_trade_usd`` from the config
    and the depth caps derived from the venues, which hold slippage inside
    the configured budget on both sides.
    """
    max_trade = config.capital.resolved_max_trade_usd()

    bid_terms = [
        ("cex_settlement", inventory.cex_settlement_usd),
        ("dex_token", inventory.dex_token_usd),
        ("max_trade", max_trade),
        ("dex_depth", dex_depth_cap_usd),
        ("cex_depth", cex_depth_cap_usd),
    ]
    ask_terms = [
        ("cex_token", inventory.cex_token_usd),
        ("dex_quote", inventory.dex_quote_usd),
        ("max_trade", max_trade),
        ("dex_depth", dex_depth_cap_usd),
        ("cex_depth", cex_depth_cap_usd),
    ]
    if route.strategy is Strategy.TRIANGULAR:
        bid_terms.append(("cex_bridge", inventory.cex_bridge_usd))

    bid_constraint, bid_usd = min(bid_terms, key=lambda item: item[1])
    ask_constraint, ask_usd = min(ask_terms, key=lambda item: item[1])

    minimum = config.capital.min_trade_usd
    if bid_usd < minimum:
        bid_usd = 0.0
    if ask_usd < minimum:
        ask_usd = 0.0

    return QuoteSizes(
        bid_usd=bid_usd,
        ask_usd=ask_usd,
        bid_constraint=bid_constraint,
        ask_constraint=ask_constraint,
    )


@dataclass
class RebalanceDecision:
    """Whether inventory is lopsided, and what the system does about it."""

    side: str
    """``bid``, ``ask`` or ``none`` -- the side whose spread is narrowed."""


def assess_inventory(
    route: Route, inventory: Inventory, config: Config
) -> RebalanceDecision:
    """Detect a depleted bucket and choose the autorebalancing response.

    Section 2.2 describes the trade-off directly: when inventory runs low at
    one venue the system either pays ``C_travel`` to rotate funds, or narrows
    the spread on the side that would refill the empty bucket, raising fill
    probability at the cost of a thinner -- possibly negative -- margin.  The
    SEI deployment chose the latter and eliminated wrapping fees entirely, at
    the cost of $47.77 in deliberately unprofitable trades.
    """
    if not config.strategy.autorebalance:
        return RebalanceDecision(side="none")

    target = config.capital.total_usd / 4.0
    threshold = target * config.strategy.inventory_low_fraction

    # A low bucket is refilled by the side that *acquires* that asset.
    if inventory.cex_token_usd < threshold or inventory.dex_quote_usd < threshold:
        # Short of token at the CEX: bid more aggressively to buy it back.
        return RebalanceDecision(side="bid")
    if inventory.cex_settlement_usd < threshold or inventory.dex_token_usd < threshold:
        return RebalanceDecision(side="ask")
    return RebalanceDecision(side="none")


def rotate_liquidity(
    route: Route,
    inventory: Inventory,
    amount_usd: float,
    config: Config,
    ledger: CostLedger,
    token_price_usd: float,
) -> bool:
    """Move ``amount_usd`` of token inventory from the CEX to the chain.

    Charges Eq. (9): the CEX withdrawal fee -- taken from KuCoin's published
    per-chain schedule for this exact token -- plus a bridge fee where one is
    needed.  Returns False when the rotation is not economic or not possible,
    which is itself a finding: a route whose token cannot be withdrawn is not
    tradeable at any spread.
    """
    if amount_usd <= 0 or inventory.cex_token_usd < amount_usd:
        return False
    chain_token = route.chain_token
    if chain_token is None or not chain_token.withdrawal_enabled:
        return False

    withdrawal_usd = chain_token.withdrawal_fee * token_price_usd
    cost = travel_cost(
        rotated_usd=amount_usd,
        withdrawal_fee_usd=withdrawal_usd,
        wrapping_fee_rate=0.0,
        wrapping_fixed_usd=0.0,
    )
    if cost.total_usd >= amount_usd:
        logger.debug(
            "rotation uneconomic for %s: fee $%.2f on $%.2f",
            route.token_symbol,
            cost.total_usd,
            amount_usd,
        )
        return False

    inventory.cex_token_usd -= amount_usd
    inventory.dex_token_usd += amount_usd - cost.total_usd
    ledger.add_travel(cost)
    return True
