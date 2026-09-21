"""Domain model: tokens, venues, pools and arbitrage routes."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from enum import Enum

from .amm import AmmModel, Pool


class Strategy(str, Enum):
    """Arbitrage topology, per Section 3.2."""

    TWO_POINT = "two_point"
    """DEX pair has a direct CEX listing: one limit order, one swap."""

    TRIANGULAR = "triangular"
    """DEX pair is mimicked with two CEX pairs via a shared quote asset."""


class Direction(str, Enum):
    """Which venue is bought and which is sold."""

    BUY_DEX_SELL_CEX = "buy_dex_sell_cex"
    BUY_CEX_SELL_DEX = "buy_cex_sell_dex"


@dataclass(frozen=True)
class ChainToken:
    """A token as it exists on one blockchain, keyed by contract address.

    Identity comes from KuCoin's own currency metadata, which publishes the
    contract address it credits deposits for on each supported chain.  Using
    that address rather than a ticker removes the symbol-collision problem:
    dozens of distinct on-chain tokens share popular tickers, and matching by
    symbol alone would pair a CEX listing with an unrelated pool.
    """

    symbol: str
    chain_id: str
    address: str
    withdrawal_fee: float = 0.0
    withdrawal_enabled: bool = True
    deposit_enabled: bool = True
    withdrawal_min: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.chain_id}:{self.address.lower()}"


@dataclass(frozen=True)
class CexSymbol:
    """A KuCoin trading pair and its live top-of-book state."""

    symbol: str
    base: str
    quote: str
    min_funds: float = 0.0
    base_min_size: float = 0.0
    price_increment: float = 0.0
    base_increment: float = 0.0
    enabled: bool = True
    last_price: float = 0.0
    best_bid: float = 0.0
    best_ask: float = 0.0
    volume_24h_usd: float = 0.0
    maker_fee: float = 0.0
    """This market's own maker fee before discounts, as a fraction.

    KuCoin publishes it per symbol in the ticker feed as a base rate times a
    class coefficient (1, 2 or 3): 0.1%, 0.2% or 0.3%. 213 of 833 USDT
    markets are class 3 and 239 class 2, so one flat schedule undercharged
    more than half the universe by two to three times. Zero means the feed
    did not say and the configured schedule applies; ``fee_source`` records
    which."""
    taker_fee: float = 0.0
    fee_source: str = "assumed"

    @property
    def mid_price(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.last_price

    @property
    def spread_bps(self) -> float:
        mid = self.mid_price
        if mid <= 0 or self.best_bid <= 0 or self.best_ask <= 0:
            return float("inf")
        return (self.best_ask - self.best_bid) / mid * 10_000.0


@dataclass
class DexPool:
    """A liquidity pool observed on a DEX, with its reserves.

    ``reserve_base``/``reserve_quote`` are the token balances reported by the
    data feed and are what the conservation function of Eq. (1) is evaluated
    against.  ``liquidity_usd`` is the feed's own TVL figure and is used only
    for filtering, never for pricing.
    """

    pair_address: str
    chain_id: str
    dex_id: str
    labels: tuple[str, ...]
    base_symbol: str
    base_address: str
    quote_symbol: str
    quote_address: str
    price_native: float
    price_usd: float
    reserve_base: float
    reserve_quote: float
    liquidity_usd: float
    volume_24h_usd: float
    txns_24h: int
    created_at_ms: int
    fee: float = 0.003
    amm_model: AmmModel = AmmModel.CPMM
    concentration: float = 1.0
    reserve_source: str = "reported"
    """``reported`` when the feed's reserves price the pool exactly,
    ``synthetic`` when balanced reserves were derived from TVL instead."""
    reserve_error: float = 0.0
    """Relative disagreement between the reserve ratio and the quoted price."""
    fee_source: str = "table"
    """``table`` when the fee is the venue's assumed default, ``declared``
    when the pool itself reported it through ``fee()``.

    The distinction has to survive a refresh.  The feed knows nothing about
    fee tiers, so every refreshed record carries the table guess; without a
    marker, a pool confirmed on chain at its real 1% tier silently reverts
    to the assumed 0.25% on the next cycle, and which value the report shows
    depends on whether a refresh or a confirmation happened last.  TUT was
    confirmed 91 times out of 166 and still reported 25 bps."""
    fetched_at: float = field(default_factory=time.time)

    @property
    def version_label(self) -> str:
        if self.labels:
            return self.labels[0].lower()
        return "v3?" if self.amm_model is AmmModel.CONCENTRATED else "v2"

    @property
    def is_concentrated(self) -> bool:
        return self.amm_model is AmmModel.CONCENTRATED

    @property
    def age_days(self) -> float:
        if not self.created_at_ms:
            return 0.0
        return max(0.0, (time.time() * 1000.0 - self.created_at_ms) / 86_400_000.0)

    @property
    def turnover(self) -> float:
        """24h volume divided by TVL.

        A proxy for how contested a pool is.  Section 4 argues that pools
        wired into DEX aggregators are continuously re-priced by routed flow
        and therefore present fewer arbitrage opportunities, while isolated
        pools let deviations persist.  High turnover indicates the former.
        """
        if self.liquidity_usd <= 0:
            return 0.0
        return self.volume_24h_usd / self.liquidity_usd

    def to_pool(self) -> Pool:
        """Project onto the pricing model of :mod:`arbsim.core.amm`.

        Reserves are guaranteed by the parser to price the pool consistently,
        so ``spot_price(pool)`` always reproduces the venue's quoted price.
        Concentrated pools are priced through a synthetic balanced pool of
        the same TVL, which understates their depth near spot and therefore
        overstates slippage -- deliberately conservative.
        """
        return Pool(
            reserve_base=self.reserve_base,
            reserve_quote=self.reserve_quote,
            fee=self.fee,
            model=AmmModel.CPMM,
            concentration=self.concentration,
        )

    def repriced(
        self,
        price_native: float,
        reserve_base: float | None = None,
        reserve_quote: float | None = None,
        observed_at: float | None = None,
        fee_bps: float | None = None,
    ) -> DexPool:
        """Return this pool re-priced at ``price_native``, from chain truth.

        Two cases, mirroring what each pool family can actually tell us:

        *Exact reserves supplied* -- a constant product pool read via
        ``getReserves``. The balances are the conservation function's own
        ``r1``/``r2``, so they give price and depth together and are used
        verbatim. This is strictly better than anything the feed provides.

        *Price only* -- a concentrated pool read via ``slot0``. The price is
        exact but the tradeable depth is spread across ticks, so balanced
        reserves are re-synthesised from TVL at the *true* price, exactly as
        the parser does for feed data. Depth stays an approximation; the
        price no longer is.

        ``price_usd`` is scaled by the same ratio as ``price_native``, since
        the quote asset's own value has not changed in the instant between
        the feed's reading and the chain's.
        """
        if price_native <= 0:
            raise ValueError(f"price must be positive, got {price_native!r}")

        scale = price_native / self.price_native if self.price_native > 0 else 1.0
        price_usd = self.price_usd * scale if self.price_usd > 0 else 0.0

        if reserve_base and reserve_quote and reserve_base > 0 and reserve_quote > 0:
            new_base, new_quote = reserve_base, reserve_quote
            source = "chain"
        else:
            if self.liquidity_usd <= 0 or price_usd <= 0:
                raise ValueError("cannot synthesise reserves without TVL and a price")
            half_value_usd = self.liquidity_usd / 2.0
            new_base = half_value_usd / price_usd
            new_quote = half_value_usd * price_native / price_usd
            source = "chain_synthetic"

        # A declared fee replaces the venue guess. Concentrated pools pick a
        # tier at creation and only they know it; the table assumed one value
        # per venue and was wrong both ways -- 1% tiers read as 0.25%, 0.01%
        # tiers read the same -- which is what turned $126.95 of simulated
        # profit into $18.22 once the real tiers were read.
        if fee_bps is None:
            fee, fee_source = self.fee, self.fee_source
        else:
            fee, fee_source = fee_bps / 10_000.0, "declared"

        return replace(
            self,
            price_native=price_native,
            price_usd=price_usd,
            reserve_base=new_base,
            reserve_quote=new_quote,
            reserve_source=source,
            reserve_error=0.0,
            fee=fee,
            fee_source=fee_source,
            fetched_at=observed_at if observed_at is not None else time.time(),
        )

    @property
    def is_chain_priced(self) -> bool:
        """Whether this snapshot's price came from the chain, not the feed."""
        return self.reserve_source.startswith("chain")

    @property
    def identifier(self) -> str:
        return f"{self.chain_id}:{self.dex_id}:{self.pair_address[:10]}"

    def as_dict(self) -> dict:
        return {
            "pair_address": self.pair_address,
            "chain": self.chain_id,
            "dex": self.dex_id,
            "labels": list(self.labels),
            "pair": f"{self.base_symbol}/{self.quote_symbol}",
            "price_usd": self.price_usd,
            "liquidity_usd": round(self.liquidity_usd, 2),
            "volume_24h_usd": round(self.volume_24h_usd, 2),
            "turnover": round(self.turnover, 4),
            "age_days": round(self.age_days, 1),
            "fee_bps": round(self.fee * 10_000, 2),
            "fee_source": self.fee_source,
            "amm_model": self.amm_model.value,
            "concentrated": self.is_concentrated,
            "reserve_source": self.reserve_source,
            "reserve_error": round(self.reserve_error, 5),
        }


@dataclass
class Route:
    """One tradeable arbitrage configuration.

    A route binds a DEX pool to the CEX leg(s) that balance it:

    * two-point -- the pool's quote token is a stablecoin and the base token
      has a direct ``BASE-USDT`` listing, so one limit order balances the
      swap;
    * triangular -- the pool is quoted in a volatile asset (WETH, SOL, ...),
      so the pool's pair is mimicked with ``BASE-USDT`` and ``QUOTE-USDT``,
      exactly as the paper mimics DFI-SOL.
    """

    token_symbol: str
    strategy: Strategy
    pool: DexPool
    cex_symbol: str
    bridge_symbol: str = ""
    needs_stable_conversion: bool = False
    chain_token: ChainToken | None = None
    gas_usd: float = 0.0
    cex_volume_24h_usd: float = 0.0
    """The CEX market's 24h turnover, used to bound participation.

    A gap can be real and still not be repeatable: harvesting it 48 times in
    twenty minutes on a market that trades $100k a day means trading several
    times the volume that actually occurred, in one direction. The flow the
    venue genuinely supports is the binding constraint, not the gap.
    """
    notes: tuple[str, ...] = ()
    max_notional_usd: float | None = None
    """Largest trade the pool honours, measured against its router.

    ``None`` means depth was never audited, and the engine sizes as it
    always has.  A number is a measured ceiling: above it the router pays
    materially less than the model predicts, because the pool's liquidity
    does not sit where ``liquidity_usd`` implies.  Zero means the pool
    failed at the smallest size the engine can send, or could not be quoted
    at all -- either way it must not be sized against.
    """
    cex_maker_fee: float = 0.0
    """The token market's fees before discounts, as the venue publishes them.

    Zero means unknown, and the configured schedule stands in. AKE-USDT is a
    class-3 market: 0.3% a side, 24 bps after the KCS discount, against the
    8 bps the flat schedule assumed. The bridge market of a triangular route
    has its own class, usually 1.
    """
    cex_taker_fee: float = 0.0
    bridge_maker_fee: float = 0.0
    bridge_taker_fee: float = 0.0
    cex_fee_source: str = "assumed"
    """``venue`` when every CEX leg's fee came from the exchange."""
    quote_chain_token: ChainToken | None = None
    """The pool's quote asset as KuCoin moves it on this chain.

    Rotating the stablecoin or bridge asset between venues needs its own
    withdrawal fee, minimum and transfer flags, exactly as the token does.
    ``None`` means KuCoin does not move that asset on this chain, and the
    quote side of the inventory can then only be refilled by trading.
    """

    def adopt_cex_fees(
        self,
        token_fees: tuple[float, float] | None,
        bridge_fees: tuple[float, float] | None,
    ) -> bool:
        """Take the fees the venue publishes; return whether anything changed.

        The source is ``venue`` only when every leg the route trades on the
        exchange has a published fee: the token market, and the bridge market
        too on a triangular route. A half-known schedule is still a guess.
        """
        before = (
            self.cex_maker_fee,
            self.cex_taker_fee,
            self.bridge_maker_fee,
            self.bridge_taker_fee,
        )
        if token_fees is not None:
            self.cex_maker_fee, self.cex_taker_fee = token_fees
        if bridge_fees is not None:
            self.bridge_maker_fee, self.bridge_taker_fee = bridge_fees
        token_known = self.cex_maker_fee > 0 and self.cex_taker_fee > 0
        bridge_known = not self.bridge_symbol or (
            self.bridge_maker_fee > 0 and self.bridge_taker_fee > 0
        )
        self.cex_fee_source = "venue" if token_known and bridge_known else "assumed"
        return before != (
            self.cex_maker_fee,
            self.cex_taker_fee,
            self.bridge_maker_fee,
            self.bridge_taker_fee,
        )

    @property
    def route_id(self) -> str:
        suffix = f"+{self.bridge_symbol}" if self.bridge_symbol else ""
        return (
            f"{self.token_symbol}|{self.strategy.value}|"
            f"{self.pool.identifier}|{self.cex_symbol}{suffix}"
        )

    @property
    def cex_symbols(self) -> tuple[str, ...]:
        """Every CEX market this route must poll."""
        if self.strategy is Strategy.TRIANGULAR and self.bridge_symbol:
            return (self.cex_symbol, self.bridge_symbol)
        return (self.cex_symbol,)

    @property
    def is_withdrawable(self) -> bool:
        """Whether the base token can actually be rotated to this chain.

        A route whose token cannot be withdrawn from, or deposited to, the
        CEX on the pool's chain can never rebalance its inventory, so the
        strategy is not implementable however attractive the spread looks.
        """
        token = self.chain_token
        if token is None:
            return False
        return token.withdrawal_enabled and token.deposit_enabled

    def as_dict(self) -> dict:
        return {
            "route_id": self.route_id,
            "token": self.token_symbol,
            "strategy": self.strategy.value,
            "cex_symbol": self.cex_symbol,
            "bridge_symbol": self.bridge_symbol,
            "needs_stable_conversion": self.needs_stable_conversion,
            "gas_usd": round(self.gas_usd, 6),
            "cex_volume_24h_usd": round(self.cex_volume_24h_usd, 2),
            "withdrawable": self.is_withdrawable,
            "withdrawal_fee_token": (
                self.chain_token.withdrawal_fee if self.chain_token else None
            ),
            "cex_maker_fee_bps": round(self.cex_maker_fee * 10_000, 2),
            "cex_taker_fee_bps": round(self.cex_taker_fee * 10_000, 2),
            "bridge_taker_fee_bps": round(self.bridge_taker_fee * 10_000, 2),
            "cex_fee_source": self.cex_fee_source,
            "max_notional_usd": self.max_notional_usd,
            "notes": list(self.notes),
            "pool": self.pool.as_dict(),
        }
