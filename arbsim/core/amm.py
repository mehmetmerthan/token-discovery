"""AMM conservation functions, spot rates and slippage.

Implements Section 2.1 of Schwertfeger & Vogt (2026), "Arbitrage trading
between decentral and central cryptocurrency exchanges".

Uniswap V2 style constant product (Eq. 1-3)::

    K = r1 * r2                                             (1)
    E2 = r1 / r2                                            (2)
    s_DEX = (x1/x2) / (r1/r2) - 1 = x1 / r1                 (3)

Eq. (3) is the paper's first-order approximation of price impact.  The exact
constant-product impact for an input ``x`` against an input-side reserve
``r_in`` is ``x / (r_in + x)``; the two agree as ``x/r_in -> 0`` and the
approximation *understates* the cost for larger trades.  Both are provided:
``slippage_pdf`` reproduces the paper, ``slippage_exact`` is used for the
simulated cash flows so that realised profits are never optimistic.

The identity that ties the two together, and which the paper's execution
equations (34)-(36) rely upon, is::

    amount_out = amount_in * spot * (1 - s_DEX) * (1 - f_DEX)

with ``s_DEX`` evaluated on the *post-fee* input.  ``amount_out`` below is an
exact rearrangement of the conservation function, so that identity holds to
floating point precision rather than approximately (see tests).

Balancer style weighted pools (Section 5, footnote 4) generalise the
conservation function to ``prod(r_i ** w_i) = K``; setting both weights to
0.5 recovers the constant product model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum


class AmmModel(str, Enum):
    """Conservation function family backing a pool."""

    CPMM = "cpmm"
    """Uniswap V2 style constant product, ``r1 * r2 = K``."""

    WEIGHTED = "weighted"
    """Balancer style weighted product, ``r1**w1 * r2**w2 = K``."""

    CONCENTRATED = "concentrated"
    """Uniswap V3/V4 style concentrated liquidity, approximated (see below)."""


class Side(str, Enum):
    """Direction of a swap, named from the perspective of the base token."""

    BUY_BASE = "buy_base"
    """Spend quote token, receive base token."""

    SELL_BASE = "sell_base"
    """Spend base token, receive quote token."""


def opposite(side: Side) -> Side:
    """Return the reverse swap direction."""
    return Side.SELL_BASE if side is Side.BUY_BASE else Side.BUY_BASE


@dataclass(frozen=True)
class Pool:
    """Immutable snapshot of an AMM pool's state.

    Reserves are denominated in whole tokens (not wei).  ``fee`` is the swap
    fee as a fraction of the input amount, e.g. ``0.003`` for 30 bps.

    ``concentration`` scales the reserves used for price-impact purposes and
    exists solely to model concentrated liquidity.  A DexScreener style feed
    reports the *total* token balances of a V3/V4 pool, but only the portion
    within active ticks is tradeable near spot.  Leaving ``concentration`` at
    1.0 therefore treats such a pool as if its whole balance were spread over
    ``[0, inf]``, which understates depth and so *overstates* slippage -- the
    conservative choice for an arbitrage feasibility study.  Values above 1.0
    model the depth uplift of concentration and should only be used when the
    tick distribution has been verified independently.
    """

    reserve_base: float
    reserve_quote: float
    fee: float = 0.003
    model: AmmModel = AmmModel.CPMM
    weight_base: float = 0.5
    weight_quote: float = 0.5
    concentration: float = 1.0

    def __post_init__(self) -> None:
        if self.reserve_base <= 0 or self.reserve_quote <= 0:
            raise ValueError(
                f"reserves must be positive, got base={self.reserve_base!r} "
                f"quote={self.reserve_quote!r}"
            )
        if not 0.0 <= self.fee < 1.0:
            raise ValueError(f"fee must be in [0, 1), got {self.fee!r}")
        if self.weight_base <= 0 or self.weight_quote <= 0:
            raise ValueError("pool weights must be positive")
        if self.concentration <= 0:
            raise ValueError("concentration must be positive")

    @property
    def invariant(self) -> float:
        """The conservation function value ``K`` of Eq. (1)."""
        if self.model is AmmModel.WEIGHTED:
            return (
                self.reserve_base**self.weight_base
                * self.reserve_quote**self.weight_quote
            )
        return self.reserve_base * self.reserve_quote

    @property
    def effective_reserve_base(self) -> float:
        """Base reserve used for price impact, after concentration scaling."""
        return self.reserve_base * self.concentration

    @property
    def effective_reserve_quote(self) -> float:
        """Quote reserve used for price impact, after concentration scaling."""
        return self.reserve_quote * self.concentration

    def reserves_for(self, side: Side) -> tuple[float, float]:
        """Return ``(reserve_in, reserve_out)`` for a swap ``side``."""
        if side is Side.BUY_BASE:
            return self.effective_reserve_quote, self.effective_reserve_base
        return self.effective_reserve_base, self.effective_reserve_quote

    def weights_for(self, side: Side) -> tuple[float, float]:
        """Return ``(weight_in, weight_out)`` for a swap ``side``."""
        if side is Side.BUY_BASE:
            return self.weight_quote, self.weight_base
        return self.weight_base, self.weight_quote


def spot_price(pool: Pool) -> float:
    """Marginal price of one base token expressed in quote tokens.

    For the constant product model this is Eq. (2) read in the direction
    quote-per-base.  For a weighted pool the marginal price generalises to
    ``(r_quote / w_quote) / (r_base / w_base)``.
    """
    if pool.model is AmmModel.WEIGHTED:
        return (pool.reserve_quote / pool.weight_quote) / (
            pool.reserve_base / pool.weight_base
        )
    return pool.reserve_quote / pool.reserve_base


def spot_price_for(pool: Pool, side: Side) -> float:
    """Marginal price as *output tokens per input token* for ``side``."""
    price = spot_price(pool)
    return 1.0 / price if side is Side.BUY_BASE else price


def slippage_pdf(pool: Pool, amount_in: float, side: Side) -> float:
    """Expected slippage per Eq. (3): ``s_DEX = x1 / r1``.

    This is the paper's closed form and is reported for comparability.  It is
    a first-order approximation that understates the cost of large trades.
    """
    _require_non_negative(amount_in)
    reserve_in, _ = pool.reserves_for(side)
    return amount_in / reserve_in


def slippage_exact(pool: Pool, amount_in: float, side: Side) -> float:
    """Exact price impact of a swap, measured on the post-fee input.

    Defined as ``1 - realised_rate / spot_rate`` where the realised rate is
    derived from the conservation function and the fee is excluded from the
    comparison, so that ``out = x * spot * (1 - s) * (1 - f)`` holds exactly.
    For the constant product model this reduces to
    ``x_eff / (r_in + x_eff)`` with ``x_eff = x * (1 - fee)``.
    """
    _require_non_negative(amount_in)
    if amount_in == 0.0:
        return 0.0
    reserve_in, _ = pool.reserves_for(side)
    amount_in_after_fee = amount_in * (1.0 - pool.fee)

    if pool.model is AmmModel.WEIGHTED:
        weight_in, weight_out = pool.weights_for(side)
        reserve_out = pool.reserves_for(side)[1]
        received = amount_out(pool, amount_in, side)
        marginal_rate = (reserve_out / weight_out) / (reserve_in / weight_in)
        realised_rate = received / amount_in_after_fee
        return 1.0 - realised_rate / marginal_rate

    return amount_in_after_fee / (reserve_in + amount_in_after_fee)


def amount_out(pool: Pool, amount_in: float, side: Side) -> float:
    """Tokens received for ``amount_in``, net of pool fee and price impact.

    Constant product (fee charged on the input, as in Uniswap V2)::

        out = r_out * x(1-f) / (r_in + x(1-f))

    Weighted product (Balancer)::

        out = r_out * (1 - (r_in / (r_in + x(1-f))) ** (w_in / w_out))
    """
    _require_non_negative(amount_in)
    if amount_in == 0.0:
        return 0.0
    reserve_in, reserve_out = pool.reserves_for(side)
    amount_in_after_fee = amount_in * (1.0 - pool.fee)

    if pool.model is AmmModel.WEIGHTED:
        weight_in, weight_out = pool.weights_for(side)
        ratio = reserve_in / (reserve_in + amount_in_after_fee)
        return reserve_out * (1.0 - ratio ** (weight_in / weight_out))

    return reserve_out * amount_in_after_fee / (reserve_in + amount_in_after_fee)


def amount_in_for_out(pool: Pool, target_out: float, side: Side) -> float:
    """Input required to receive exactly ``target_out`` tokens.

    Inverse of :func:`amount_out`.  Raises :class:`ValueError` if the pool
    cannot source the requested output (a constant product pool can never be
    fully drained).
    """
    _require_non_negative(target_out)
    if target_out == 0.0:
        return 0.0
    reserve_in, reserve_out = pool.reserves_for(side)
    if target_out >= reserve_out:
        raise ValueError(
            f"cannot withdraw {target_out} from a reserve of {reserve_out}"
        )

    if pool.model is AmmModel.WEIGHTED:
        weight_in, weight_out = pool.weights_for(side)
        ratio = (1.0 - target_out / reserve_out) ** (weight_out / weight_in)
        amount_in_after_fee = reserve_in * (1.0 / ratio - 1.0)
    else:
        amount_in_after_fee = reserve_in * target_out / (reserve_out - target_out)
    return amount_in_after_fee / (1.0 - pool.fee)


def max_amount_in_for_impact(pool: Pool, max_slippage: float, side: Side) -> float:
    """Largest input whose exact price impact stays within ``max_slippage``.

    Used to cap quote sizes so that the DEX leg's slippage -- and with it the
    economic incentive for a sandwich attacker (Section 2.3) -- stays bounded.
    """
    if not 0.0 < max_slippage < 1.0:
        raise ValueError(f"max_slippage must be in (0, 1), got {max_slippage!r}")
    reserve_in, _ = pool.reserves_for(side)

    if pool.model is AmmModel.WEIGHTED:
        return _solve_monotone(
            lambda x: slippage_exact(pool, x, side),
            target=max_slippage,
            lower=0.0,
            upper=reserve_in * 1e3,
        )

    amount_in_after_fee = reserve_in * max_slippage / (1.0 - max_slippage)
    return amount_in_after_fee / (1.0 - pool.fee)


def apply_swap(pool: Pool, amount_in: float, side: Side) -> tuple[Pool, float]:
    """Execute a swap and return ``(new_pool, amount_out)``.

    Reserves move by the *gross* input (the fee accrues to the pool) and by
    the computed output, so repeated calls compound price impact exactly as a
    real pool would.
    """
    received = amount_out(pool, amount_in, side)
    if side is Side.BUY_BASE:
        new_base = pool.reserve_base - received
        new_quote = pool.reserve_quote + amount_in
    else:
        new_base = pool.reserve_base + amount_in
        new_quote = pool.reserve_quote - received
    return (
        Pool(
            reserve_base=new_base,
            reserve_quote=new_quote,
            fee=pool.fee,
            model=pool.model,
            weight_base=pool.weight_base,
            weight_quote=pool.weight_quote,
            concentration=pool.concentration,
        ),
        received,
    )


def price_after_swap(pool: Pool, amount_in: float, side: Side) -> float:
    """Spot price once ``amount_in`` has traded through the pool.

    This is the mempool calculation of Section 2.3 for a single pending
    transaction: Eq. (12) for a base-side trade, Eq. (18) for a quote-side
    trade.  Chaining calls reproduces Eq. (15) and Eq. (21), and because the
    chaining is order sensitive it also reproduces Table 1's distinction
    between fair ordering and fee ordering.
    """
    updated, _ = apply_swap(pool, amount_in, side)
    return spot_price(updated)


def price_after_sequence(
    pool: Pool, trades: list[tuple[float, Side]]
) -> float:
    """Spot price after applying pending mempool ``trades`` in order.

    Section 2.3 shows that the resulting price depends on the *sequence*, not
    just the set, of pending transactions: fair (timestamp) ordering and fee
    ordering generally yield different spot prices for the same two trades.
    Passing the same trades in a different order reproduces that divergence,
    which is the quantity plotted in Fig. 1.
    """
    current = pool
    for amount_in, side in trades:
        current, _ = apply_swap(current, amount_in, side)
    return spot_price(current)


def _require_non_negative(value: float) -> None:
    if not math.isfinite(value):
        raise ValueError(f"amount must be finite, got {value!r}")
    if value < 0:
        raise ValueError(f"amount must be non-negative, got {value!r}")


def _solve_monotone(
    func,
    target: float,
    lower: float,
    upper: float,
    tolerance: float = 1e-12,
    max_iterations: int = 200,
) -> float:
    """Bisect an increasing ``func`` for ``func(x) == target``."""
    if func(upper) < target:
        return upper
    for _ in range(max_iterations):
        middle = 0.5 * (lower + upper)
        if func(middle) < target:
            lower = middle
        else:
            upper = middle
        if upper - lower <= tolerance * max(1.0, upper):
            break
    return 0.5 * (lower + upper)
