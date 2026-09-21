"""Virtual execution of arbitrage cycles.

Implements step 5 of Fig. 2 and Eq. (32)-(43).  Nothing here touches a real
exchange: every leg is priced against a live market snapshot and settled into
a :class:`~arbsim.core.profit.RoundTrip` ledger.

Two execution styles are modelled.

**Maker cycles** follow the paper's own strategy: a limit order rests in the
CEX book at the DEX price plus or minus ``rho``, and when the market crosses
it the remaining legs fire to rebalance the position.  The limit order pays
the maker fee and no slippage; the balancing legs pay their own costs.

**Taker cycles** cross the spread on both venues.  They are what most
descriptions of "cross-exchange arbitrage" mean, they need no fill to occur,
and they establish whether a gap was executable at a given instant.

Both styles return to the starting inventory composition, so the closing
balance is realised profit and not an unhedged directional position -- the
"balanced arbitrage trade" the paper insists on.
"""

from __future__ import annotations

import logging

from ..config import Config
from ..core.amm import Pool, Side, amount_in_for_out, amount_out, slippage_exact
from ..core.models import Direction, Route, Strategy
from ..core.orderbook import BookFill, Fill, OrderBook
from ..core.profit import RoundTrip
from .quoting import venue_fees

logger = logging.getLogger(__name__)

STABLE_PRICE_USD = 1.0
"""Dollar stablecoins are valued at par.

The paper makes the same assumption for its SEI deployment, where USDT and
USDC are treated as maintaining parity.  The residual risk is carried
explicitly by ``stable_conversion_fee`` rather than being ignored.
"""


class MarketView:
    """Everything one route needs to price a cycle at a single instant."""

    def __init__(
        self,
        route: Route,
        pool: Pool,
        token_book: OrderBook,
        bridge_book: OrderBook | None,
        bridge_price_usd: float,
    ) -> None:
        self.route = route
        self.pool = pool
        self.token_book = token_book
        self.bridge_book = bridge_book
        self.bridge_price_usd = bridge_price_usd

    @property
    def is_triangular(self) -> bool:
        return self.route.strategy is Strategy.TRIANGULAR

    @property
    def quote_asset_price_usd(self) -> float:
        """USD price of the pool's quote asset."""
        return self.bridge_price_usd if self.is_triangular else STABLE_PRICE_USD

    def usable(self) -> bool:
        if not self.token_book.is_valid:
            return False
        if self.is_triangular:
            if self.bridge_book is None or not self.bridge_book.is_valid:
                return False
            if self.bridge_price_usd <= 0:
                return False
        return True

    def with_pool(self, pool: Pool) -> MarketView:
        """The same instant, priced against a different pool state."""
        return MarketView(
            route=self.route,
            pool=pool,
            token_book=self.token_book,
            bridge_book=self.bridge_book,
            bridge_price_usd=self.bridge_price_usd,
        )


def execute_maker_cycle(
    view: MarketView,
    side: str,
    fill_notional_usd: float,
    fill_price: float,
    config: Config,
) -> RoundTrip:
    """Settle a cycle that began with a filled limit order.

    ``side`` is the side of *our* resting order: ``bid`` means the order
    bought the token at the CEX, ``ask`` means it sold.  ``fill_price`` is
    the limit price, which executes exactly -- a limit order carries no
    slippage, which is why Eq. (6) omits ``s_CEX``.
    """
    route = view.route
    fees = venue_fees(route, config)
    trip = RoundTrip(label=f"{route.route_id}|maker|{side}")
    trip.notional_usd = fill_notional_usd

    if fill_notional_usd <= 0 or fill_price <= 0:
        return trip.abort("empty fill")
    if not view.usable():
        return trip.abort("market data unusable")

    token_quantity = fill_notional_usd / fill_price
    limit_fee_usd = fill_notional_usd * fees.cex_limit_fee  # Eq. (33)

    if side == "bid":
        # Eq. (32): bought token with settlement funds at the limit price.
        trip.spend(
            fill_notional_usd + limit_fee_usd,
            "cex_limit_buy",
            price=fill_price,
            token_quantity=token_quantity,
            fee_usd=limit_fee_usd,
        )
        trip.ledger.cex_fees_usd += limit_fee_usd
        _sell_token_on_dex(view, trip, token_quantity, config)
    elif side == "ask":
        # Sold token at the limit price; proceeds net of the maker fee.
        trip.receive(
            fill_notional_usd - limit_fee_usd,
            "cex_limit_sell",
            price=fill_price,
            token_quantity=token_quantity,
            fee_usd=limit_fee_usd,
        )
        trip.ledger.cex_fees_usd += limit_fee_usd
        _buy_token_on_dex(view, trip, token_quantity, config)
    else:
        return trip.abort(f"unknown side {side!r}")

    return trip


def execute_taker_cycle(
    view: MarketView,
    direction: Direction,
    notional_usd: float,
    config: Config,
) -> RoundTrip:
    """Settle a cycle that crosses the spread on both venues."""
    route = view.route
    trip = RoundTrip(label=f"{route.route_id}|taker|{direction.value}")
    trip.notional_usd = notional_usd

    if notional_usd <= 0:
        return trip.abort("zero notional")
    if not view.usable():
        return trip.abort("market data unusable")

    if direction is Direction.BUY_DEX_SELL_CEX:
        token_quantity, quote_spent = _buy_token_on_dex_for_notional(
            view, trip, notional_usd, config
        )
        if token_quantity <= 0:
            return trip.abort("dex leg produced nothing")
        if not _sell_token_on_cex(view, trip, token_quantity, config):
            return trip.abort("insufficient cex bid depth")
        if view.is_triangular:
            # Eq. (40)-(43): the bridge spent on chain is bought back at the
            # CEX with the settlement funds the token sale produced. Until
            # this leg existed every buy-DEX-sell-CEX triangular cycle
            # closed short of bridge and long of USDT, and was booked one
            # exchange leg cheaper than the balanced cycle -- 8 bps of fee
            # where the opposite direction paid 16, on 300 of the 682
            # trades in the 16.8-hour run.
            _buy_bridge_on_cex(view, trip, quote_spent, config)
            if trip.aborted:
                return trip
    else:
        token_quantity = _buy_token_on_cex(view, trip, notional_usd, config)
        if token_quantity <= 0:
            return trip.abort("insufficient cex ask depth")
        _sell_token_on_dex(view, trip, token_quantity, config)

    return trip


# ---------------------------------------------------------------------------
# Legs
# ---------------------------------------------------------------------------


def _sell_token_on_dex(
    view: MarketView, trip: RoundTrip, token_quantity: float, config: Config
) -> None:
    """Swap ``token_quantity`` into the pool's quote asset, then unwind it.

    Eq. (34) for a two-point route, Eq. (36)-(39) for a triangular one, where
    the bridge asset received on-chain is immediately sold at the CEX to
    return to settlement currency.
    """
    route = view.route
    fees = venue_fees(route, config)

    quote_received = amount_out(view.pool, token_quantity, Side.SELL_BASE)
    slippage = slippage_exact(view.pool, token_quantity, Side.SELL_BASE)
    token_price_usd = view.pool.reserve_quote / view.pool.reserve_base
    gross_usd = token_quantity * token_price_usd * view.quote_asset_price_usd

    trip.ledger.dex_fees_usd += gross_usd * view.pool.fee
    trip.ledger.dex_slippage_usd += gross_usd * slippage
    trip.ledger.add_gas(route.pool.chain_id, fees.gas_usd)
    trip.spend(fees.gas_usd, "gas", chain=route.pool.chain_id)
    trip.dex_swap = (Side.SELL_BASE, token_quantity)

    if view.is_triangular:
        trip.legs.append(
            {
                "leg": "dex_sell_token",
                "token_in": token_quantity,
                "bridge_out": quote_received,
                "slippage_bps": round(slippage * 10_000, 3),
            }
        )
        _sell_bridge_on_cex(view, trip, quote_received, config)
        return

    proceeds_usd = quote_received * STABLE_PRICE_USD
    conversion_usd = 0.0
    if route.needs_stable_conversion:
        conversion_usd = proceeds_usd * fees.stable_conversion_fee
        trip.ledger.cex_fees_usd += conversion_usd
    trip.receive(
        proceeds_usd - conversion_usd,
        "dex_sell_token",
        token_in=token_quantity,
        quote_out=quote_received,
        slippage_bps=round(slippage * 10_000, 3),
        conversion_usd=conversion_usd,
    )


def _buy_token_on_dex(
    view: MarketView, trip: RoundTrip, token_quantity: float, config: Config
) -> None:
    """Buy exactly ``token_quantity`` back from the pool.

    Eq. (35) and Eq. (40)-(43).  Sizing on the *output* is what keeps the
    position balanced: the inventory sold at the CEX is replaced exactly, so
    the cycle closes flat rather than leaving directional exposure.
    """
    route = view.route
    fees = venue_fees(route, config)

    try:
        quote_needed = amount_in_for_out(view.pool, token_quantity, Side.BUY_BASE)
    except ValueError:
        trip.abort("pool too shallow to repurchase")
        return

    slippage = slippage_exact(view.pool, quote_needed, Side.BUY_BASE)
    token_price_usd = view.pool.reserve_quote / view.pool.reserve_base
    gross_usd = token_quantity * token_price_usd * view.quote_asset_price_usd

    trip.ledger.dex_fees_usd += gross_usd * view.pool.fee
    trip.ledger.dex_slippage_usd += gross_usd * slippage
    trip.ledger.add_gas(route.pool.chain_id, fees.gas_usd)
    trip.spend(fees.gas_usd, "gas", chain=route.pool.chain_id)
    trip.dex_swap = (Side.BUY_BASE, quote_needed)

    if view.is_triangular:
        trip.legs.append(
            {
                "leg": "dex_buy_token",
                "bridge_in": quote_needed,
                "token_out": token_quantity,
                "slippage_bps": round(slippage * 10_000, 3),
            }
        )
        _buy_bridge_on_cex(view, trip, quote_needed, config)
        return

    cost_usd = quote_needed * STABLE_PRICE_USD
    conversion_usd = 0.0
    if route.needs_stable_conversion:
        conversion_usd = cost_usd * fees.stable_conversion_fee
        trip.ledger.cex_fees_usd += conversion_usd
    trip.spend(
        cost_usd + conversion_usd,
        "dex_buy_token",
        quote_in=quote_needed,
        token_out=token_quantity,
        slippage_bps=round(slippage * 10_000, 3),
        conversion_usd=conversion_usd,
    )


def _buy_token_on_dex_for_notional(
    view: MarketView, trip: RoundTrip, notional_usd: float, config: Config
) -> tuple[float, float]:
    """Spend ``notional_usd`` of the quote asset on the token.

    Returns ``(tokens received, quote spent)``.  On a two-point route the
    quote is a stablecoin and its spend is booked here.  On a triangular
    route the quote is the bridge asset, and what it costs in USD is decided
    by the CEX leg that buys it back (Eq. 40-43), so only gas is booked
    here; valuing the bridge at the ticker mid *and* charging the repurchase
    would count it twice.
    """
    route = view.route
    fees = venue_fees(route, config)
    quote_price = view.quote_asset_price_usd
    if quote_price <= 0:
        return 0.0, 0.0

    quote_in = notional_usd / quote_price
    token_out = amount_out(view.pool, quote_in, Side.BUY_BASE)
    slippage = slippage_exact(view.pool, quote_in, Side.BUY_BASE)

    trip.ledger.dex_fees_usd += notional_usd * view.pool.fee
    trip.ledger.dex_slippage_usd += notional_usd * slippage
    trip.ledger.add_gas(route.pool.chain_id, fees.gas_usd)
    trip.dex_swap = (Side.BUY_BASE, quote_in)

    conversion_usd = (
        notional_usd * fees.stable_conversion_fee
        if route.needs_stable_conversion
        else 0.0
    )
    if conversion_usd:
        trip.ledger.cex_fees_usd += conversion_usd

    if view.is_triangular:
        trip.spend(fees.gas_usd + conversion_usd, "gas", chain=route.pool.chain_id)
        trip.legs.append(
            {
                "leg": "dex_buy_token",
                "bridge_in": quote_in,
                "token_out": token_out,
                "slippage_bps": round(slippage * 10_000, 3),
            }
        )
        return token_out, quote_in

    trip.spend(
        notional_usd + fees.gas_usd + conversion_usd,
        "dex_buy_token",
        quote_in=quote_in,
        token_out=token_out,
        slippage_bps=round(slippage * 10_000, 3),
    )
    return token_out, quote_in


def _sell_token_on_cex(
    view: MarketView, trip: RoundTrip, token_quantity: float, config: Config
) -> bool:
    """Market-sell the token, walking the visible bid side (Eq. 4-5)."""
    fees = venue_fees(view.route, config)
    fill = view.token_book.sell_base(token_quantity)
    if fill.is_empty or fill.exhausted:
        return False

    fee_usd = fill.quote_amount * fees.cex_market_fee
    trip.ledger.cex_fees_usd += fee_usd
    trip.ledger.cex_slippage_usd += fill.quote_amount * fill.slippage
    trip.fills.append(BookFill(view.route.cex_symbol, "bids", fill))
    trip.receive(
        fill.quote_amount - fee_usd,
        "cex_market_sell_token",
        token_in=token_quantity,
        average_price=fill.average_price,
        slippage_bps=round(fill.slippage * 10_000, 3),
        fee_usd=fee_usd,
    )
    return True


def _buy_token_on_cex(
    view: MarketView, trip: RoundTrip, notional_usd: float, config: Config
) -> float:
    """Market-buy the token with ``notional_usd``; return tokens acquired."""
    fees = venue_fees(view.route, config)
    fill = view.token_book.buy_with_quote(notional_usd)
    if fill.is_empty or fill.exhausted:
        return 0.0

    fee_usd = fill.quote_amount * fees.cex_market_fee
    trip.ledger.cex_fees_usd += fee_usd
    trip.ledger.cex_slippage_usd += fill.quote_amount * fill.slippage
    trip.fills.append(BookFill(view.route.cex_symbol, "asks", fill))
    trip.spend(
        fill.quote_amount + fee_usd,
        "cex_market_buy_token",
        token_out=fill.base_amount,
        average_price=fill.average_price,
        slippage_bps=round(fill.slippage * 10_000, 3),
        fee_usd=fee_usd,
    )
    return fill.base_amount


def _sell_bridge_on_cex(
    view: MarketView, trip: RoundTrip, bridge_quantity: float, config: Config
) -> None:
    """Eq. (37)-(39): sell the bridge asset to return to settlement funds."""
    fees = venue_fees(view.route, config)
    fill = _walk_bridge(view, bridge_quantity, selling=True)
    if fill is None or fill.is_empty:
        trip.abort("insufficient bridge bid depth")
        return

    fee_usd = fill.quote_amount * fees.effective_bridge_market_fee
    trip.ledger.cex_fees_usd += fee_usd
    trip.ledger.cex_slippage_usd += fill.quote_amount * fill.slippage
    trip.fills.append(BookFill(view.route.bridge_symbol, "bids", fill))
    trip.receive(
        fill.quote_amount - fee_usd,
        "cex_market_sell_bridge",
        bridge_in=bridge_quantity,
        average_price=fill.average_price,
        slippage_bps=round(fill.slippage * 10_000, 3),
        fee_usd=fee_usd,
    )


def _buy_bridge_on_cex(
    view: MarketView, trip: RoundTrip, bridge_quantity: float, config: Config
) -> None:
    """Eq. (41)-(43): buy back the bridge asset spent on-chain."""
    fees = venue_fees(view.route, config)
    fill = _walk_bridge(view, bridge_quantity, selling=False)
    if fill is None or fill.is_empty:
        trip.abort("insufficient bridge ask depth")
        return

    fee_usd = fill.quote_amount * fees.effective_bridge_market_fee
    trip.ledger.cex_fees_usd += fee_usd
    trip.ledger.cex_slippage_usd += fill.quote_amount * fill.slippage
    trip.fills.append(BookFill(view.route.bridge_symbol, "asks", fill))
    trip.spend(
        fill.quote_amount + fee_usd,
        "cex_market_buy_bridge",
        bridge_out=bridge_quantity,
        average_price=fill.average_price,
        slippage_bps=round(fill.slippage * 10_000, 3),
        fee_usd=fee_usd,
    )


def _walk_bridge(
    view: MarketView, bridge_quantity: float, selling: bool
) -> Fill | None:
    """Walk the bridge market's book for an exact bridge quantity.

    Selling consumes bids directly.  Buying a *quantity* rather than spending
    a budget requires inverting the ask walk, so the required notional is
    found by bisection on the visible book -- a monotone problem, and one
    that correctly reports exhaustion when the book is too thin.
    """
    book = view.bridge_book
    if book is None or not book.is_valid:
        return None
    if selling:
        fill = book.sell_base(bridge_quantity)
        return None if fill.exhausted else fill

    total_ask_notional = sum(level.price * level.size for level in book.asks)
    if total_ask_notional <= 0:
        return None

    low, high = 0.0, total_ask_notional
    fill = book.buy_with_quote(high)
    if fill.base_amount < bridge_quantity:
        return None
    for _ in range(60):
        middle = 0.5 * (low + high)
        trial = book.buy_with_quote(middle)
        if trial.base_amount < bridge_quantity:
            low = middle
        else:
            high = middle
        if high - low <= max(1e-9, high * 1e-9):
            break
    return book.buy_with_quote(high)
