"""Operational cost model.

Implements Section 2.2 of Schwertfeger & Vogt (2026)::

    c_trade^two-point = f_CEXlimit + f_DEX + s_DEX                    (6)
    c_trade^triangular = f_CEXlimit + f_CEXmarket + f_DEX
                         + s_CEX + s_DEX                              (7)
    C_travel = F_withdrawal + F_wrapping                              (9)

All rates are handled internally as fractions and surfaced in basis points,
the unit the paper reports in.

The distinction that matters for strategy design is fixed versus variable
cost.  ``c_trade`` scales with trade size, so it sets the minimum viable
spread ``rho``.  ``F_transaction`` (on-chain gas) and ``F_withdrawal`` are
fixed per event, so they set a minimum viable *size*: below it the trade is
unprofitable no matter how wide the spread, which is why the paper observes
that high-gas chains require large limit order volumes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

BPS = 10_000.0


def to_bps(fraction: float) -> float:
    """Convert a fraction to basis points."""
    return fraction * BPS


def from_bps(bps: float) -> float:
    """Convert basis points to a fraction."""
    return bps / BPS


@dataclass(frozen=True)
class VenueFees:
    """Fee schedule for one CEX/DEX pairing, as fractions of notional.

    ``cex_limit_fee`` is the maker fee paid on the resting limit order and
    ``cex_market_fee`` the taker fee on the balancing market order.  The
    paper's KuCoin configuration applies a 20% KCS holding discount, taking
    20 bps to 16 bps and 10 bps to 8 bps; :func:`kucoin_fees` reproduces that.
    """

    cex_limit_fee: float
    cex_market_fee: float
    dex_fee: float
    gas_usd: float = 0.0
    stable_conversion_fee: float = 0.0
    bridge_market_fee: float = 0.0
    """Taker fee on the bridge market of a triangular route.

    The bridge (ETH-USDT, BNB-USDT) is usually a class-A market while the
    token market is not, so the two CEX legs of one cycle can carry
    different fees. Zero means "same as the token market", which keeps the
    paper's single-schedule example intact.
    """

    @property
    def effective_bridge_market_fee(self) -> float:
        return self.bridge_market_fee if self.bridge_market_fee > 0 else self.cex_market_fee


def kucoin_fees(
    maker_fee: float,
    taker_fee: float,
    kcs_discount: float = 0.20,
    holds_kcs: bool = True,
) -> tuple[float, float]:
    """Apply the KCS holding discount to a (maker, taker) fee pair.

    Returns fees as fractions.  With the paper's inputs -- 20 bps maker,
    10 bps taker, 20% discount -- this returns (0.0016, 0.0008).
    """
    if not holds_kcs:
        return maker_fee, taker_fee
    multiplier = 1.0 - kcs_discount
    return maker_fee * multiplier, taker_fee * multiplier


@dataclass(frozen=True)
class TradeCost:
    """Decomposed per-trade cost, in basis points of traded notional.

    ``total_bps`` is Eq. (6) or Eq. (7) depending on ``strategy``.  Gas is
    reported separately in USD because it is a fixed cost that does not scale
    with notional and therefore cannot be expressed in bps without fixing a
    trade size.
    """

    strategy: str
    cex_limit_fee_bps: float
    cex_market_fee_bps: float
    dex_fee_bps: float
    cex_slippage_bps: float
    dex_slippage_bps: float
    stable_conversion_bps: float
    gas_usd: float

    @property
    def total_bps(self) -> float:
        return (
            self.cex_limit_fee_bps
            + self.cex_market_fee_bps
            + self.dex_fee_bps
            + self.cex_slippage_bps
            + self.dex_slippage_bps
            + self.stable_conversion_bps
        )

    def total_usd(self, notional_usd: float) -> float:
        """Full cost of a trade of ``notional_usd``, including fixed gas."""
        return from_bps(self.total_bps) * notional_usd + self.gas_usd

    def breakeven_spread_bps(self, notional_usd: float) -> float:
        """Spread ``rho`` at which this trade exactly breaks even.

        Variable costs plus gas amortised over the notional.  This is the
        floor the configured spread must clear for the route to be viable.
        """
        if notional_usd <= 0:
            return float("inf")
        return self.total_bps + to_bps(self.gas_usd / notional_usd)

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "cex_limit_fee_bps": round(self.cex_limit_fee_bps, 4),
            "cex_market_fee_bps": round(self.cex_market_fee_bps, 4),
            "dex_fee_bps": round(self.dex_fee_bps, 4),
            "cex_slippage_bps": round(self.cex_slippage_bps, 4),
            "dex_slippage_bps": round(self.dex_slippage_bps, 4),
            "stable_conversion_bps": round(self.stable_conversion_bps, 4),
            "gas_usd": round(self.gas_usd, 6),
            "total_bps": round(self.total_bps, 4),
        }


def two_point_trade_cost(
    fees: VenueFees,
    dex_slippage: float,
    cex_slippage: float = 0.0,
    include_stable_conversion: bool = False,
    style: str = "maker",
) -> TradeCost:
    """Eq. (6): one CEX order plus one DEX swap.

    ``style`` says how the single CEX leg executes. The paper's cycle rests a
    limit order (``maker``): no taker fee, no slippage, which is why Eq. (6)
    omits ``s_CEX``. A cycle that crosses the spread instead (``taker``) pays
    the market fee and whatever slippage the book charges, and does not pay
    the limit fee -- there is only one CEX leg, so charging both, as the old
    "taker-side variant" did whenever slippage was passed, counted a fee
    nobody would be billed.

    ``include_stable_conversion`` covers the case the paper flags in its SEI
    deployment: the DEX pair is quoted in USDC while the CEX pair is quoted
    in USDT, so an extra stablecoin conversion is required at the CEX.
    """
    taker = style == "taker"
    return TradeCost(
        strategy="two_point",
        cex_limit_fee_bps=0.0 if taker else to_bps(fees.cex_limit_fee),
        cex_market_fee_bps=to_bps(fees.cex_market_fee) if taker else 0.0,
        dex_fee_bps=to_bps(fees.dex_fee),
        cex_slippage_bps=to_bps(cex_slippage),
        dex_slippage_bps=to_bps(dex_slippage),
        stable_conversion_bps=(
            to_bps(fees.stable_conversion_fee) if include_stable_conversion else 0.0
        ),
        gas_usd=fees.gas_usd,
    )


def triangular_trade_cost(
    fees: VenueFees,
    dex_slippage: float,
    cex_slippage: float,
    include_stable_conversion: bool = False,
    style: str = "maker",
) -> TradeCost:
    """Eq. (7): CEX limit order + CEX market order + DEX swap.

    The extra CEX market order is what lets the bot trade a DEX pair that has
    no direct CEX listing (the paper's DFI-SOL case, mimicked with DFI-USDT
    and SOL-USDT).  It costs an additional taker fee and, unlike a limit
    order, is exposed to order book slippage.

    The bridge leg is always a market order and pays the bridge market's own
    fee. The token leg is a limit order in the paper's design (``maker``) or
    a market order when the cycle crosses an open gap (``taker``); either way
    it pays that market's own fee, which on KuCoin depends on the token's
    class and is usually not the bridge's.
    """
    taker = style == "taker"
    token_leg_bps = to_bps(fees.cex_market_fee if taker else fees.cex_limit_fee)
    bridge_leg_bps = to_bps(fees.effective_bridge_market_fee)
    return TradeCost(
        strategy="triangular",
        cex_limit_fee_bps=0.0 if taker else token_leg_bps,
        cex_market_fee_bps=bridge_leg_bps + (token_leg_bps if taker else 0.0),
        dex_fee_bps=to_bps(fees.dex_fee),
        cex_slippage_bps=to_bps(cex_slippage),
        dex_slippage_bps=to_bps(dex_slippage),
        stable_conversion_bps=(
            to_bps(fees.stable_conversion_fee) if include_stable_conversion else 0.0
        ),
        gas_usd=fees.gas_usd,
    )


@dataclass(frozen=True)
class TravelCost:
    """Eq. (9): the cost of rotating liquidity between venues.

    ``withdrawal_usd`` is the CEX withdrawal fee (fixed per event, taken from
    KuCoin's published per-chain schedule).  ``wrapping_usd`` covers a
    bridge/wrapping provider and has both a variable component (the paper's
    DeFiChain provider charged 25 bps of wrapped volume) and a fixed one (the
    destination-chain transaction fee).

    Because both components are largely fixed, travel cost per dollar moved
    falls as the rotation size grows -- the economies-of-scale effect the
    paper documents when comparing its dMFP and dD6K systems.
    """

    withdrawal_usd: float
    wrapping_usd: float

    @property
    def total_usd(self) -> float:
        return self.withdrawal_usd + self.wrapping_usd

    def as_bps_of(self, notional_usd: float) -> float:
        """Travel cost expressed against the rotated notional."""
        if notional_usd <= 0:
            return float("inf")
        return to_bps(self.total_usd / notional_usd)


def travel_cost(
    rotated_usd: float,
    withdrawal_fee_usd: float,
    wrapping_fee_rate: float = 0.0,
    wrapping_fixed_usd: float = 0.0,
) -> TravelCost:
    """Build an Eq. (9) travel cost for rotating ``rotated_usd``."""
    if rotated_usd < 0:
        raise ValueError("rotated notional must be non-negative")
    return TravelCost(
        withdrawal_usd=withdrawal_fee_usd,
        wrapping_usd=rotated_usd * wrapping_fee_rate + wrapping_fixed_usd,
    )


# ---------------------------------------------------------------------------
# Reference tables
# ---------------------------------------------------------------------------

# Swap fee by DexScreener ``dexId`` and version label.  A DexScreener feed
# does not expose the fee tier of a concentrated-liquidity pool, so V3/V4
# entries fall back to the most common tier.  Every value is overridable from
# config; the default is deliberately on the expensive side.
DEX_FEE_TABLE: dict[str, float] = {
    "uniswap": 0.0030,
    "uniswap:v2": 0.0030,
    "uniswap:v3": 0.0030,
    "uniswap:v4": 0.0030,
    "pancakeswap": 0.0025,
    "pancakeswap:v2": 0.0025,
    "pancakeswap:v3": 0.0025,
    "sushiswap": 0.0030,
    "quickswap": 0.0030,
    "camelot": 0.0030,
    "aerodrome": 0.0030,
    "velodrome": 0.0030,
    "raydium": 0.0025,
    "raydium:clmm": 0.0025,
    "orca": 0.0030,
    "meteora": 0.0030,
    "jellyverse": 0.0030,
    "balancer": 0.0030,
    "curve": 0.0004,
    "traderjoe": 0.0030,
    "biswap": 0.0010,
    "apeswap": 0.0020,
    "spookyswap": 0.0030,
    "thena": 0.0030,
    "ston": 0.0020,
    "dedust": 0.0025,
    "cetus": 0.0025,
    "turbos": 0.0030,
    "hyperion": 0.0030,
    "momentum": 0.0025,
    "sunswap": 0.0030,
    "stellarx": 0.0030,
}
DEFAULT_DEX_FEE = 0.0030

# Representative on-chain cost of a single swap, in USD (``F_transaction``).
# The paper stresses that this term alone can decide a strategy: Ethereum
# swaps ranged from $5 to $85 over its sample, while Solana rarely exceeded
# 10 cents.  Values are overridable from config.
#
# This is now only the fallback: the engine reads ``eth_gasPrice`` per chain
# and prices it (``gas_usd_from_price``).  The table was 5-26 times above a
# swap's real cost when that was checked on 2026-09-23 -- BSC at 0.05 gwei x
# ~150k gas x BNB ~$766 is ~$0.006 against $0.15 here -- so the four chains
# measured that day carry the measured value (RPC reads of eth_gasPrice at
# 150k gas, native token at its KuCoin price); the rest are unmeasured.
CHAIN_GAS_USD: dict[str, float] = {
    "ethereum": 0.05,  # measured 2026-09-23 (was 2.50)
    "bsc": 0.006,  # measured 2026-09-23 (was 0.15)
    "polygon": 0.02,
    "arbitrum": 0.031,  # measured 2026-09-23 (was 0.05)
    "optimism": 0.03,
    "base": 0.023,  # measured 2026-09-23 (was 0.02)
    "avalanche": 0.05,
    "solana": 0.02,
    "sei": 0.02,
    "sui": 0.01,
    "aptos": 0.01,
    "ton": 0.05,
    "tron": 1.50,
    "linea": 0.05,
    "scroll": 0.05,
    "zksync": 0.05,
    "blast": 0.02,
    "mantle": 0.02,
    "celo": 0.01,
    "fantom": 0.01,
    "cronos": 0.10,
    "hyperliquid": 0.02,
    "berachain": 0.02,
    "unichain": 0.02,
    "abstract": 0.02,
    "worldchain": 0.02,
}
DEFAULT_CHAIN_GAS_USD = 0.50

SWAP_GAS_UNITS = 150_000
"""Gas one DEX swap uses, to turn a gas price into a cost.

A V2 ``swapExactTokensForTokens`` of one hop runs about 100-130k gas and a
V3 ``exactInputSingle`` about 110-160k depending on ticks crossed; 150k is
the upper middle, so the cost errs slightly high.  On rollups (Arbitrum,
Base, Optimism) ``eth_gasPrice`` prices only L2 execution, not the L1 data
fee; since blobs that fee is a fraction of a cent for a swap, and it is
not included."""

CHAIN_NATIVE_SYMBOL: dict[str, str] = {
    "ethereum": "ETH",
    "bsc": "BNB",
    "arbitrum": "ETH",
    "base": "ETH",
    "optimism": "ETH",
    "linea": "ETH",
    "scroll": "ETH",
    "zksync": "ETH",
    "blast": "ETH",
    "unichain": "ETH",
    "polygon": "POL",
    "avalanche": "AVAX",
    "mantle": "MNT",
    "celo": "CELO",
    "cronos": "CRO",
}
"""The asset each EVM chain charges gas in, as KuCoin lists it against USDT."""


def gas_usd_from_price(
    gas_price_wei: int | float,
    native_price_usd: float,
    gas_units: int | float = SWAP_GAS_UNITS,
) -> float:
    """USD cost of one swap at ``gas_price_wei`` with the native token at
    ``native_price_usd``."""
    if gas_price_wei <= 0 or native_price_usd <= 0 or gas_units <= 0:
        return 0.0
    return float(gas_price_wei) * float(gas_units) / 1e18 * native_price_usd


def dex_fee_for(dex_id: str, labels: list[str] | None = None) -> float:
    """Look up the swap fee for a DexScreener ``dexId``/label combination."""
    key = (dex_id or "").lower()
    for label in labels or []:
        versioned = f"{key}:{str(label).lower()}"
        if versioned in DEX_FEE_TABLE:
            return DEX_FEE_TABLE[versioned]
    return DEX_FEE_TABLE.get(key, DEFAULT_DEX_FEE)


def gas_for(chain_id: str, overrides: dict[str, float] | None = None) -> float:
    """Look up the per-swap gas cost for a chain, in USD."""
    key = (chain_id or "").lower()
    if overrides and key in overrides:
        return overrides[key]
    return CHAIN_GAS_USD.get(key, DEFAULT_CHAIN_GAS_USD)


@dataclass
class CostLedger:
    """Running tally of every cost a simulated system incurs.

    Mirrors the cost breakdown the paper reports per system (Table 3), so a
    simulation run can be compared line by line against the published
    figures: trading fees, slippage, gas, withdrawals and wrapping.
    """

    cex_fees_usd: float = 0.0
    dex_fees_usd: float = 0.0
    cex_slippage_usd: float = 0.0
    dex_slippage_usd: float = 0.0
    gas_usd: float = 0.0
    withdrawal_usd: float = 0.0
    wrapping_usd: float = 0.0
    withdrawal_count: int = 0
    wrapping_count: int = 0
    per_chain_gas_usd: dict[str, float] = field(default_factory=dict)

    @property
    def trading_costs_usd(self) -> float:
        """Costs that scale with trade size."""
        return (
            self.cex_fees_usd
            + self.dex_fees_usd
            + self.cex_slippage_usd
            + self.dex_slippage_usd
        )

    @property
    def travel_costs_usd(self) -> float:
        """Eq. (9) costs, incurred when liquidity rotates between venues."""
        return self.withdrawal_usd + self.wrapping_usd

    @property
    def total_usd(self) -> float:
        return self.trading_costs_usd + self.gas_usd + self.travel_costs_usd

    def add_gas(self, chain_id: str, amount_usd: float) -> None:
        self.gas_usd += amount_usd
        self.per_chain_gas_usd[chain_id] = (
            self.per_chain_gas_usd.get(chain_id, 0.0) + amount_usd
        )

    def add_travel(self, cost: TravelCost) -> None:
        if cost.withdrawal_usd:
            self.withdrawal_usd += cost.withdrawal_usd
            self.withdrawal_count += 1
        if cost.wrapping_usd:
            self.wrapping_usd += cost.wrapping_usd
            self.wrapping_count += 1

    def merge(self, other: CostLedger) -> None:
        self.cex_fees_usd += other.cex_fees_usd
        self.dex_fees_usd += other.dex_fees_usd
        self.cex_slippage_usd += other.cex_slippage_usd
        self.dex_slippage_usd += other.dex_slippage_usd
        self.gas_usd += other.gas_usd
        self.withdrawal_usd += other.withdrawal_usd
        self.wrapping_usd += other.wrapping_usd
        self.withdrawal_count += other.withdrawal_count
        self.wrapping_count += other.wrapping_count
        for chain, amount in other.per_chain_gas_usd.items():
            self.per_chain_gas_usd[chain] = (
                self.per_chain_gas_usd.get(chain, 0.0) + amount
            )

    def as_dict(self) -> dict:
        return {
            "cex_fees_usd": round(self.cex_fees_usd, 4),
            "dex_fees_usd": round(self.dex_fees_usd, 4),
            "cex_slippage_usd": round(self.cex_slippage_usd, 4),
            "dex_slippage_usd": round(self.dex_slippage_usd, 4),
            "gas_usd": round(self.gas_usd, 4),
            "withdrawal_usd": round(self.withdrawal_usd, 4),
            "wrapping_usd": round(self.wrapping_usd, 4),
            "withdrawal_count": self.withdrawal_count,
            "wrapping_count": self.wrapping_count,
            "trading_costs_usd": round(self.trading_costs_usd, 4),
            "travel_costs_usd": round(self.travel_costs_usd, 4),
            "total_usd": round(self.total_usd, 4),
        }
