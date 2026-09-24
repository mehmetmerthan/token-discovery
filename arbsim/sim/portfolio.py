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
class Transit:
    """Funds moving between venues: spendable at neither until they land."""

    arrives_at: float
    bucket: str
    amount_usd: float


@dataclass
class Inventory:
    """Balances held for one route, valued in USD at each mark.

    ``cex_settlement`` is USDT held at the exchange.  ``dex_quote`` is the
    pool's quote asset held on-chain -- a stablecoin for a two-point route,
    the bridge asset for a triangular one.  ``cex_bridge`` is the bridge
    asset held at the exchange, which a triangular bid consumes when it sells
    the asset it is about to receive on-chain (Eq. 24, Eq. 37).

    ``in_transit`` holds what has left one venue and not yet reached the
    other.  A withdrawal the exchange is still processing and a deposit the
    chain is still confirming are worth nothing to either leg meanwhile.
    """

    cex_settlement_usd: float = 0.0
    cex_token_usd: float = 0.0
    cex_bridge_usd: float = 0.0
    dex_token_usd: float = 0.0
    dex_quote_usd: float = 0.0
    in_transit: list = field(default_factory=list)

    @property
    def total_usd(self) -> float:
        return (
            self.cex_settlement_usd
            + self.cex_token_usd
            + self.cex_bridge_usd
            + self.dex_token_usd
            + self.dex_quote_usd
            + self.in_transit_usd
        )

    @property
    def in_transit_usd(self) -> float:
        return sum(transit.amount_usd for transit in self.in_transit)

    def pending_usd(self, bucket: str) -> float:
        """What is on its way to ``bucket`` and has not arrived."""
        return sum(t.amount_usd for t in self.in_transit if t.bucket == bucket)

    def settle_transit(self, now: float) -> int:
        """Land every transfer whose time has come; return how many."""
        arrived = [t for t in self.in_transit if t.arrives_at <= now]
        for transit in arrived:
            setattr(self, transit.bucket, getattr(self, transit.bucket) + transit.amount_usd)
        if arrived:
            self.in_transit = [t for t in self.in_transit if t.arrives_at > now]
        return len(arrived)

    def as_dict(self) -> dict:
        return {
            "cex_settlement_usd": round(self.cex_settlement_usd, 2),
            "cex_token_usd": round(self.cex_token_usd, 2),
            "cex_bridge_usd": round(self.cex_bridge_usd, 2),
            "dex_token_usd": round(self.dex_token_usd, 2),
            "dex_quote_usd": round(self.dex_quote_usd, 2),
            "in_transit_usd": round(self.in_transit_usd, 2),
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
    cex_depth_cap_usd: float | tuple[float, float],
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

    ``cex_depth_cap_usd`` is either one figure for both sides or the pair
    ``(bid_cap, ask_cap)`` from :func:`arbsim.sim.quoting.cex_depth_caps_usd`.
    Our bid walks the exchange's asks and our ask walks its bids, so a
    one-directional trade is capped only by the side it walks: one figure
    for both let a thin bid side cap a buy that never touches it.
    """
    max_trade = config.capital.resolved_max_trade_usd()
    if isinstance(cex_depth_cap_usd, tuple):
        cex_bid_cap, cex_ask_cap = cex_depth_cap_usd
    else:
        cex_bid_cap = cex_ask_cap = cex_depth_cap_usd

    bid_terms = [
        ("cex_settlement", inventory.cex_settlement_usd),
        ("dex_token", inventory.dex_token_usd),
        ("max_trade", max_trade),
        ("dex_depth", dex_depth_cap_usd),
        ("cex_depth", cex_bid_cap),
    ]
    ask_terms = [
        ("cex_token", inventory.cex_token_usd),
        ("dex_quote", inventory.dex_quote_usd),
        ("max_trade", max_trade),
        ("dex_depth", dex_depth_cap_usd),
        ("cex_depth", cex_ask_cap),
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


WITHDRAWAL_DELAY_SECONDS: dict[str, float] = {
    "bsc": 600.0,
    "base": 600.0,
    "arbitrum": 600.0,
    "optimism": 600.0,
    "polygon": 600.0,
    "avalanche": 600.0,
    "ethereum": 900.0,
}
"""Seconds from requesting a KuCoin withdrawal to the funds being spendable
on chain: the exchange's processing plus one confirmation. Assumed, not
measured; a real operator should replace these with their own timings."""

DEPOSIT_DELAY_SECONDS: dict[str, float] = {
    "bsc": 120.0,
    "avalanche": 120.0,
    "base": 300.0,
    "arbitrum": 300.0,
    "optimism": 300.0,
    "polygon": 600.0,
    "ethereum": 900.0,
}
"""Seconds from sending a deposit to KuCoin crediting it: the chain's
confirmation count at its block time, plus the exchange's own delay.
Assumed, not measured."""


def withdrawal_delay_seconds(chain: str, config: Config) -> float:
    rotation = config.rotation
    key = (chain or "").lower()
    if key in rotation.withdrawal_delay_seconds:
        return rotation.withdrawal_delay_seconds[key]
    return WITHDRAWAL_DELAY_SECONDS.get(key, rotation.default_withdrawal_delay_seconds)


def deposit_delay_seconds(chain: str, config: Config) -> float:
    rotation = config.rotation
    key = (chain or "").lower()
    if key in rotation.deposit_delay_seconds:
        return rotation.deposit_delay_seconds[key]
    return DEPOSIT_DELAY_SECONDS.get(key, rotation.default_deposit_delay_seconds)


@dataclass(frozen=True)
class RotationOutcome:
    """What a requested transfer did, or why it did not happen."""

    ok: bool
    reason: str = ""
    cost_usd: float = 0.0
    arrives_in_seconds: float = 0.0


def rotate(
    route: Route,
    inventory: Inventory,
    source: str,
    destination: str,
    amount_usd: float,
    config: Config,
    ledger: CostLedger,
    asset_price_usd: float,
    now: float | None,
    preview: bool = False,
) -> RotationOutcome:
    """Move ``amount_usd`` from one venue's bucket to the other venue's.

    Four moves exist, two per asset: the token and the pool's quote asset
    can each be withdrawn from the exchange to the chain or deposited from
    the chain to the exchange.  A withdrawal pays KuCoin's published fee for
    that asset on that chain (Eq. 9) and must clear its minimum; a deposit
    pays one on-chain transfer's gas.  Either way the funds are in transit
    for the chain's delay and spendable at neither venue meanwhile.  With
    ``now`` of ``None`` the transfer lands at once, which is the paper's
    instant-rotation reading and exists for comparison.

    Returns why a move was refused rather than silently doing nothing: a
    token that cannot be withdrawn, or whose minimum exceeds a quarter of
    the capital, is not tradeable at any spread.  With ``preview`` the
    outcome is computed and nothing is moved or charged, so a caller can
    decide whether the route can afford it.
    """
    if amount_usd <= 0 or getattr(inventory, source, 0.0) < amount_usd:
        return RotationOutcome(False, "insufficient source")
    to_chain = destination.startswith("dex_")
    asset = route.chain_token if "token" in source else route.quote_chain_token
    if asset is None:
        return RotationOutcome(False, "asset unknown on this chain")
    chain = route.pool.chain_id

    if to_chain:
        if not asset.withdrawal_enabled:
            return RotationOutcome(False, "withdrawals disabled")
        if asset_price_usd <= 0:
            return RotationOutcome(False, "no price for the asset")
        minimum_usd = asset.withdrawal_min * asset_price_usd
        if amount_usd < minimum_usd:
            return RotationOutcome(False, "below withdrawal minimum")
        cost = travel_cost(
            rotated_usd=amount_usd,
            withdrawal_fee_usd=asset.withdrawal_fee * asset_price_usd,
            wrapping_fee_rate=0.0,
            wrapping_fixed_usd=0.0,
        )
        if cost.total_usd >= amount_usd:
            return RotationOutcome(False, "fee exceeds amount")
        arriving = amount_usd - cost.total_usd
        cost_usd = cost.total_usd
        delay = withdrawal_delay_seconds(chain, config)
        if preview:
            return RotationOutcome(True, "", cost_usd, delay)
        ledger.add_travel(cost)
    else:
        if not asset.deposit_enabled:
            return RotationOutcome(False, "deposits disabled")
        gas_usd = route.gas_usd
        if gas_usd >= amount_usd:
            return RotationOutcome(False, "gas exceeds amount")
        arriving = amount_usd
        cost_usd = gas_usd
        delay = deposit_delay_seconds(chain, config)
        if preview:
            return RotationOutcome(True, "", cost_usd, delay)
        ledger.add_gas(chain, gas_usd)

    setattr(inventory, source, getattr(inventory, source) - amount_usd)
    if now is None:
        setattr(inventory, destination, getattr(inventory, destination) + arriving)
        delay = 0.0
    else:
        inventory.in_transit.append(Transit(now + delay, destination, arriving))
    return RotationOutcome(True, "", cost_usd, delay)


def rotate_liquidity(
    route: Route,
    inventory: Inventory,
    amount_usd: float,
    config: Config,
    ledger: CostLedger,
    token_price_usd: float,
    now: float | None = None,
) -> bool:
    """Move ``amount_usd`` of token inventory from the CEX to the chain.

    Charges Eq. (9): the CEX withdrawal fee -- taken from KuCoin's published
    per-chain schedule for this exact token.  Returns False when the
    rotation is not economic or not possible, which is itself a finding: a
    route whose token cannot be withdrawn is not tradeable at any spread.
    Instant unless ``now`` is given; see :func:`rotate`.
    """
    outcome = rotate(
        route, inventory, "cex_token_usd", "dex_token_usd", amount_usd, config,
        ledger, token_price_usd, now,
    )
    if not outcome.ok:
        logger.debug("rotation refused for %s: %s", route.token_symbol, outcome.reason)
    return outcome.ok
