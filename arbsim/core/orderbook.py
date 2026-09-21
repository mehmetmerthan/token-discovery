"""Limit order book mechanics and CEX slippage.

Implements the CEX half of Section 2.1 of Schwertfeger & Vogt (2026)::

    P_realized = sum_i (x_i * P_i) / x                       (4)
    s_CEX      = P_realized / P_spot - 1                     (5)

A market order walks the book level by level; a limit order executes at a
fixed price and therefore carries no slippage, which is why the paper's
two-point cost function Eq. (6) omits ``s_CEX`` while the triangular cost
function Eq. (7) includes it.

The paper notes two reasons why Eq. (5) is only an estimate in practice
(Section 2.1): high-frequency quote churn makes the sampled book stale, and
venues such as KuCoin support hidden orders, so the visible book understates
true depth.  Walking the *visible* book is therefore conservative -- it
overstates the slippage an order would really pay.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class Level:
    """A single price level. ``size`` is denominated in the base currency."""

    price: float
    size: float


@dataclass(frozen=True)
class Fill:
    """Result of walking an order book.

    ``base_amount`` and ``quote_amount`` are the two sides of the executed
    cash flow; ``average_price`` is Eq. (4).  ``exhausted`` is True when the
    visible book ran out before the requested size was filled, in which case
    the amounts describe the *partial* fill.
    """

    base_amount: float
    quote_amount: float
    average_price: float
    slippage: float
    levels_consumed: int
    exhausted: bool
    consumed: tuple[tuple[float, float], ...] = ()
    """``(price, base quantity)`` taken from each level, in walk order.

    What a fill removed from the book is what the book no longer holds for
    the next fill. A simulator that walks a fresh snapshot every cycle
    without this list eats the same resting order again and again.
    """

    @property
    def is_empty(self) -> bool:
        return self.base_amount <= 0.0


@dataclass(frozen=True)
class BookFill:
    """A fill and the market and side of the book it was walked against."""

    symbol: str
    book_side: str
    """``asks`` when we bought, ``bids`` when we sold."""
    fill: Fill


@dataclass(frozen=True)
class OrderBook:
    """Level-2 snapshot. Bids descend in price, asks ascend."""

    symbol: str
    bids: tuple[Level, ...] = field(default_factory=tuple)
    asks: tuple[Level, ...] = field(default_factory=tuple)
    timestamp_ms: int = 0
    sequence: int = 0
    """The venue's update sequence for this snapshot; 0 when unknown.

    Two snapshots with the same sequence are the same book: nothing traded,
    nothing was placed or pulled. Zero never means "unchanged".
    """

    @classmethod
    def from_raw(
        cls,
        symbol: str,
        bids: list[list[str]],
        asks: list[list[str]],
        timestamp_ms: int = 0,
        sequence: int = 0,
    ) -> OrderBook:
        """Build from KuCoin's ``[[price, size], ...]`` string arrays.

        Levels are re-sorted defensively and zero-size levels dropped, so a
        malformed or out-of-order snapshot cannot silently corrupt a walk.
        """
        parsed_bids = tuple(
            sorted(
                (
                    Level(float(price), float(size))
                    for price, size in bids
                    if float(size) > 0
                ),
                key=lambda level: level.price,
                reverse=True,
            )
        )
        parsed_asks = tuple(
            sorted(
                (
                    Level(float(price), float(size))
                    for price, size in asks
                    if float(size) > 0
                ),
                key=lambda level: level.price,
            )
        )
        return cls(
            symbol=symbol,
            bids=parsed_bids,
            asks=parsed_asks,
            timestamp_ms=timestamp_ms,
            sequence=sequence,
        )

    def less(
        self,
        asks_taken: dict[float, float] | None,
        bids_taken: dict[float, float] | None,
    ) -> OrderBook:
        """This book with quantities we already took removed from it.

        ``asks_taken``/``bids_taken`` map a price level to the base quantity
        our own earlier fills consumed there. A level that still shows at
        that price is reduced by that much and dropped when nothing is
        left; a level no longer in the snapshot is simply absent, so its
        entry has no effect. This is how a simulator stops eating the same
        resting order on every cycle.
        """
        if not asks_taken and not bids_taken:
            return self
        return replace(
            self,
            asks=_subtract(self.asks, asks_taken or {}),
            bids=_subtract(self.bids, bids_taken or {}),
        )

    @property
    def is_valid(self) -> bool:
        """True when both sides are populated and not crossed."""
        if not self.bids or not self.asks:
            return False
        return self.bids[0].price < self.asks[0].price

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else 0.0

    @property
    def mid_price(self) -> float:
        """Arithmetic mid. Zero when either side is missing."""
        if not self.is_valid:
            return 0.0
        return 0.5 * (self.best_bid + self.best_ask)

    @property
    def spread_bps(self) -> float:
        """Quoted bid-ask spread in basis points of the mid price."""
        if not self.is_valid:
            return float("inf")
        return (self.best_ask - self.best_bid) / self.mid_price * 10_000.0

    def buy_with_quote(self, quote_budget: float) -> Fill:
        """Market-buy base currency by spending up to ``quote_budget``.

        Walks the ask side.  ``slippage`` is Eq. (5) against the best ask,
        expressed as a positive cost.
        """
        if quote_budget <= 0 or not self.asks:
            return _empty_fill()

        reference_price = self.best_ask
        base_filled = 0.0
        quote_spent = 0.0
        levels = 0
        consumed: list[tuple[float, float]] = []
        for level in self.asks:
            levels += 1
            level_quote_capacity = level.price * level.size
            remaining = quote_budget - quote_spent
            if remaining <= level_quote_capacity:
                taken = remaining / level.price
                base_filled += taken
                quote_spent += remaining
                consumed.append((level.price, taken))
                break
            base_filled += level.size
            quote_spent += level_quote_capacity
            consumed.append((level.price, level.size))
        exhausted = quote_spent < quote_budget * (1.0 - 1e-12)

        average_price = quote_spent / base_filled if base_filled else 0.0
        slippage = (
            average_price / reference_price - 1.0 if reference_price else 0.0
        )
        return Fill(
            base_amount=base_filled,
            quote_amount=quote_spent,
            average_price=average_price,
            slippage=slippage,
            levels_consumed=levels,
            exhausted=exhausted,
            consumed=tuple(consumed),
        )

    def sell_base(self, base_amount: float) -> Fill:
        """Market-sell ``base_amount`` of base currency.

        Walks the bid side.  ``slippage`` is Eq. (5) against the best bid,
        expressed as a positive cost (a seller realises a *lower* price, so
        the raw ratio is negated to keep the sign convention "cost > 0").
        """
        if base_amount <= 0 or not self.bids:
            return _empty_fill()

        reference_price = self.best_bid
        base_filled = 0.0
        quote_received = 0.0
        levels = 0
        consumed: list[tuple[float, float]] = []
        for level in self.bids:
            levels += 1
            remaining = base_amount - base_filled
            if remaining <= level.size:
                base_filled += remaining
                quote_received += remaining * level.price
                consumed.append((level.price, remaining))
                break
            base_filled += level.size
            quote_received += level.size * level.price
            consumed.append((level.price, level.size))
        exhausted = base_filled < base_amount * (1.0 - 1e-12)

        average_price = quote_received / base_filled if base_filled else 0.0
        slippage = (
            1.0 - average_price / reference_price if reference_price else 0.0
        )
        return Fill(
            base_amount=base_filled,
            quote_amount=quote_received,
            average_price=average_price,
            slippage=slippage,
            levels_consumed=levels,
            exhausted=exhausted,
            consumed=tuple(consumed),
        )

    def depth_quote_within(self, bps: float, side: str) -> float:
        """Notional (quote currency) resting within ``bps`` of the mid price.

        A liquidity proxy in the spirit of Brauneis et al. (2021), used to
        size quotes and to score how contestable a market is.
        """
        if not self.is_valid:
            return 0.0
        mid = self.mid_price
        limit = bps / 10_000.0
        total = 0.0
        if side == "ask":
            for level in self.asks:
                if level.price / mid - 1.0 > limit:
                    break
                total += level.price * level.size
        else:
            for level in self.bids:
                if 1.0 - level.price / mid > limit:
                    break
                total += level.price * level.size
        return total

    def quote_notional_available_at_or_better(
        self, price: float, side: str
    ) -> float:
        """Resting notional that would trade against a limit order at ``price``.

        ``side`` is the side of *our* order.  For our bid, counterparties are
        the asks priced at or below our bid; for our ask, the bids priced at
        or above it.  This is how a fill is detected in the simulation: the
        book must actually cross our quote for it to execute, and only the
        crossing depth can fill (Fig. 2, step 3a), which is what produces the
        partial fills the paper describes in step 4.
        """
        total = 0.0
        if side == "bid":
            for level in self.asks:
                if level.price > price:
                    break
                total += level.price * level.size
        else:
            for level in self.bids:
                if level.price < price:
                    break
                total += level.price * level.size
        return total


def _empty_fill() -> Fill:
    return Fill(
        base_amount=0.0,
        quote_amount=0.0,
        average_price=0.0,
        slippage=0.0,
        levels_consumed=0,
        exhausted=True,
        consumed=(),
    )


def _subtract(levels: tuple[Level, ...], taken: dict[float, float]) -> tuple[Level, ...]:
    """Reduce each level by the quantity taken at its price; drop empties.

    Prices are matched with a relative tolerance rather than exactly: both
    sides come from the same parsed decimals, but a float compare that can
    miss by one ulp would quietly let a level through untouched.
    """
    if not taken:
        return levels
    kept: list[Level] = []
    for level in levels:
        removed = 0.0
        for price, quantity in taken.items():
            if math.isclose(price, level.price, rel_tol=1e-12, abs_tol=0.0):
                removed += quantity
        left = level.size - removed
        if left > level.size * 1e-12 and left > 0.0:
            kept.append(Level(level.price, left) if removed else level)
    return tuple(kept)
