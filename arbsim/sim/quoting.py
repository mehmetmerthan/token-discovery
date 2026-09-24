"""Quote construction: spread selection, limit prices and depth caps.

Implements steps 1-2 of the bot design in Fig. 2 and Eq. (26)-(29)::

    two-point   P_bid = P^DEX_TOKEN-USDT * (1 - rho)          (26)
                P_ask = P^DEX_TOKEN-USDT * (1 + rho)          (27)
    triangular  P_bid = P^DEX_TOKEN-QUOTE * P^CEX_QUOTE-USDT
                        * (1 - rho)                           (28)
                P_ask = P^DEX_TOKEN-QUOTE * P^CEX_QUOTE-USDT
                        * (1 + rho)                           (29)

The reference price is always the DEX price, converted to USDT through the
CEX market that will later execute the balancing trade.  That is what makes
the strategy an arbitrage rather than a directional bet: the quote is
anchored to the venue the position will be unwound against.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..config import Config
from ..core.amm import Pool, Side, max_amount_in_for_impact, spot_price
from ..core.costs import (
    VenueFees,
    kucoin_fees,
    triangular_trade_cost,
    two_point_trade_cost,
)
from ..core.models import Route, Strategy
from ..core.orderbook import OrderBook


@dataclass(frozen=True)
class Quote:
    """A two-sided quote in the ``TOKEN-USDT`` market."""

    bid_price: float
    ask_price: float
    bid_usd: float
    ask_usd: float
    reference_price_usd: float
    bid_spread_bps: float
    ask_spread_bps: float
    placed_at: float

    @property
    def has_bid(self) -> bool:
        return self.bid_usd > 0 and self.bid_price > 0

    @property
    def has_ask(self) -> bool:
        return self.ask_usd > 0 and self.ask_price > 0


def venue_fees(route: Route, config: Config) -> VenueFees:
    """Assemble the fee schedule that applies to one route.

    The CEX fees are the ones the venue publishes for this route's markets
    (``Route.cex_*_fee``, read from the ticker feed) with the KCS discount
    applied on top; the configured schedule is only the fallback for a market
    the feed said nothing about. The flat schedule was the class-A figure,
    and the tokens this scanner selects are mostly class B and C.
    """
    schedule = config.fees
    maker_rate = route.cex_maker_fee if route.cex_maker_fee > 0 else schedule.cex_maker_fee
    taker_rate = route.cex_taker_fee if route.cex_taker_fee > 0 else schedule.cex_taker_fee
    bridge_rate = (
        route.bridge_taker_fee if route.bridge_taker_fee > 0 else schedule.cex_taker_fee
    )
    maker, taker = kucoin_fees(
        maker_rate,
        taker_rate,
        kcs_discount=schedule.kcs_discount,
        holds_kcs=schedule.holds_kcs,
    )
    _, bridge = kucoin_fees(
        bridge_rate,
        bridge_rate,
        kcs_discount=schedule.kcs_discount,
        holds_kcs=schedule.holds_kcs,
    )
    return VenueFees(
        cex_limit_fee=maker,
        cex_market_fee=taker,
        dex_fee=route.pool.fee,
        gas_usd=route.gas_usd,
        stable_conversion_fee=schedule.stable_conversion_fee,
        bridge_market_fee=bridge,
    )


def breakeven_spread_bps(
    route: Route,
    config: Config,
    notional_usd: float,
    dex_slippage: float,
    cex_slippage: float,
    style: str = "taker",
) -> float:
    """Spread at which a cycle of ``notional_usd`` exactly covers its costs.

    Includes gas amortised over the notional, which is what makes small
    trades on expensive chains structurally unviable regardless of spread.

    ``style`` is how the token leg executes at the CEX: ``taker`` for a
    cycle that crosses an open gap, which is what this engine sends, and
    ``maker`` for a resting quote.
    """
    fees = venue_fees(route, config)
    if route.strategy is Strategy.TWO_POINT:
        cost = two_point_trade_cost(
            fees,
            dex_slippage=dex_slippage,
            cex_slippage=cex_slippage,
            include_stable_conversion=route.needs_stable_conversion,
            style=style,
        )
    else:
        cost = triangular_trade_cost(
            fees,
            dex_slippage=dex_slippage,
            cex_slippage=cex_slippage,
            include_stable_conversion=route.needs_stable_conversion,
            style=style,
        )
    return cost.breakeven_spread_bps(notional_usd)


def choose_spread_bps(
    route: Route,
    config: Config,
    notional_usd: float,
    dex_slippage: float,
    cex_slippage: float,
    style: str = "taker",
) -> float:
    """Pick ``rho`` for a route.

    The paper hand-tunes one spread per deployment from that environment's
    cost structure -- 120 bps on DeFiChain, reduced to 75 bps on SEI once
    fees fell.  Scanning hundreds of heterogeneous routes makes a single
    constant meaningless: 120 bps is unreachable on a liquid major and far
    too thin on a high-gas chain.  With ``auto_spread`` each route instead
    quotes at its own break-even plus a target margin, which is the same
    reasoning applied per route rather than per deployment.
    """
    strategy = config.strategy
    if not strategy.auto_spread:
        return strategy.spread_bps
    breakeven = breakeven_spread_bps(
        route, config, notional_usd, dex_slippage, cex_slippage, style=style
    )
    spread = breakeven + strategy.target_margin_bps
    return max(strategy.min_spread_bps, min(strategy.max_spread_bps, spread))


def dex_depth_cap_usd(pool: Pool, price_usd: float, max_slippage: float) -> float:
    """Largest USD trade whose DEX price impact stays inside the budget.

    Evaluated on the base-selling direction and converted to USD.  Keeping
    impact small is not only a cost control: Section 2.3 shows the profit
    available to a sandwich attacker scales with the victim's price impact,
    so a small ``s_DEX`` is also the defence against being sandwiched.
    """
    if price_usd <= 0:
        return 0.0
    max_base = max_amount_in_for_impact(pool, max_slippage, Side.SELL_BASE)
    return max_base * price_usd


def cex_depth_caps_usd(book: OrderBook, max_slippage: float) -> tuple[float, float]:
    """Largest USD market order each side of the book absorbs inside the budget.

    Returns ``(bid_cap, ask_cap)`` in the vocabulary of our own quote: our
    bid buys at the exchange and walks the *asks*, our ask sells there and
    walks the *bids*.  Each side is measured from its own touch, because
    slippage is what a market order pays beyond the best price it can get,
    not beyond the mid.

    Measured from the mid, both sides of a book wider than twice the budget
    are empty -- 50 bps of budget sees nothing on a 150 bps book -- and the
    thin books where CEX-DEX gaps live are exactly the wide ones: the
    2026-09-24 audit replayed the final 12-hour recording through the
    engine and found POP sized to $0-15.9 at the analyser's trade times,
    3 engine trades against 29 in the analyser on the same data.

    The visible book understates true depth where hidden orders are
    supported, so these caps are conservative.
    """
    if not book.is_valid:
        return 0.0, 0.0
    limit = max_slippage
    asks = 0.0
    touch = book.asks[0].price
    for level in book.asks:
        if level.price / touch - 1.0 > limit:
            break
        asks += level.price * level.size
    bids = 0.0
    touch = book.bids[0].price
    for level in book.bids:
        if 1.0 - level.price / touch > limit:
            break
        bids += level.price * level.size
    return asks, bids


def cex_depth_cap_usd(book: OrderBook, max_slippage: float) -> float:
    """One figure for callers that size both sides of a quote with it.

    The smaller of :func:`cex_depth_caps_usd`'s two sides, each measured
    from its own touch.  A cycle that only ever walks one side is capped by
    the other as well, which errs toward trading less; callers that know
    the side should use the pair.
    """
    return min(cex_depth_caps_usd(book, max_slippage))


def reference_price_usd(route: Route, pool: Pool, bridge_price_usd: float) -> float:
    """DEX price of the token in USDT terms.

    Two-point routes read the pool price directly (the quote asset is a
    dollar stablecoin).  Triangular routes multiply the pool's native price
    by the bridge asset's CEX price, per Eq. (28)/(29).
    """
    native = spot_price(pool)
    if route.strategy is Strategy.TWO_POINT:
        return native
    return native * bridge_price_usd


def build_quote(
    route: Route,
    pool: Pool,
    bridge_price_usd: float,
    bid_usd: float,
    ask_usd: float,
    spread_bps: float,
    now: float,
    bid_spread_bps: float | None = None,
    ask_spread_bps: float | None = None,
) -> Quote:
    """Eq. (26)-(29): place a two-sided quote around the DEX reference price.

    ``bid_spread_bps``/``ask_spread_bps`` allow one side to be narrowed
    independently, which is how autorebalancing refills a depleted bucket.
    """
    reference = reference_price_usd(route, pool, bridge_price_usd)
    bid_bps = spread_bps if bid_spread_bps is None else bid_spread_bps
    ask_bps = spread_bps if ask_spread_bps is None else ask_spread_bps
    return Quote(
        bid_price=reference * (1.0 - bid_bps / 10_000.0),
        ask_price=reference * (1.0 + ask_bps / 10_000.0),
        bid_usd=bid_usd,
        ask_usd=ask_usd,
        reference_price_usd=reference,
        bid_spread_bps=bid_bps,
        ask_spread_bps=ask_bps,
        placed_at=now,
    )


def quote_is_marketable(quote: Quote, book: OrderBook) -> tuple[bool, bool]:
    """Whether each side of a quote would execute immediately on placement.

    A bid at or above the best ask -- or an ask at or below the best bid --
    is not a resting maker order at all; it crosses the spread and takes
    liquidity.  That situation is a live, immediately executable arbitrage
    rather than a quote to be monitored, and the engine routes it to the
    taker path instead of pretending it rests in the book.
    """
    if not book.is_valid:
        return False, False
    bid_marketable = quote.has_bid and quote.bid_price >= book.best_ask
    ask_marketable = quote.has_ask and quote.ask_price <= book.best_bid
    return bid_marketable, ask_marketable


def deviation_bps(old_price: float, new_price: float) -> float:
    """Signed price change in basis points, used by steps 3b and 3c."""
    if old_price <= 0:
        return 0.0
    return (new_price / old_price - 1.0) * 10_000.0
