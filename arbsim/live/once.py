"""One live cycle, decided the way the simulator decides, and nothing more.

``scripts/live_once.py`` is the only caller.  This module holds the parts of
it that are arithmetic rather than I/O, so each can be tested without a
chain or an exchange:

*The decision* is the engine's own taker condition, exactly as
``TokenBot._execute_taker`` and ``measure_taker_reality`` evaluate it: the
pool's price as the reference, the route's break-even at the market's own
fee class plus the target margin, and a quote around the reference that
must cross the fresh book.  The simulator stops there and prices the cycle
from its models.  A live cycle cannot: it is then priced again from what the
venues say they would do -- the pool's quoter for the exact amount in the
exact direction, and the book walked for the exact size only as far as the
hedge's own limit -- and it goes ahead only when that executable figure also
clears the minimum profit and the hedge fills in full inside its limit.

*The sizing* turns dollars into the integers each venue takes: raw token
units at the token's on-chain decimals, and a hedge size on the exchange's
base increment.  A sale on chain is sized in the exchange's increment first,
so the hedge that buys it back is the same quantity and leaves no remainder.

*The preflight* compares what both venues hold with what the cycle spends:
the token going in, the chain's own currency for gas (an approval and a
swap, at twice the current price), and the exchange balance the hedge
trades from.

*The reconciliation* states what each balance should be afterwards from
what the cycle reports, so a difference -- ours or the venue's -- is found
before the next cycle rather than after it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from pathlib import Path

from ..core.amm import Side, slippage_exact
from ..core.models import Strategy
from ..sim.quoting import (
    breakeven_spread_bps,
    build_quote,
    choose_spread_bps,
    quote_is_marketable,
    reference_price_usd,
    venue_fees,
)
from .cycle import HEDGE_HEADROOM, Direction
from .kucoin_trade import SymbolRules, format_decimal, to_decimal

APPROVAL_GAS_BUDGET = 80_000
"""Gas an ERC-20 approval is budgeted: USDT on BSC estimated 51,936 for a
transfer on 2026-09-24; approvals cost about the same."""

SWAP_GAS_BUDGET = 350_000
"""Gas a single-pool swap is budgeted.  POP's multicall swap through the
SmartRouter estimated 162,573; this is twice that and a margin."""

GAS_PRICE_HEADROOM = 2
"""The preflight prices its gas budget at twice the current price, so a
wallet that just clears it is not refused by a spike between the check
and the send."""

HEDGE_BALANCE_HEADROOM = HEDGE_HEADROOM
"""What a hedge may sell above the quoted delivery.  A swap can deliver
more than its quote when the pool moves our way before the block; the
exchange must hold that too, or the hedge fails after the swap settles."""

DECISION_MAX_AGE_S = 30.0
"""How long after the decision the operator's confirmation may come.  The
swap's deadline is 120 s from the plan; a confirmation inside 30 s leaves
it most of that, and the book it was decided on is still recent."""

_PRECISION = 80


@dataclass
class TakerCondition:
    """The engine's taker test on one fresh snapshot."""

    direction: str
    """``Direction.*``, or ``""`` when neither side of the quote crosses."""
    reference: float
    breakeven_bps: float
    spread_bps: float
    our_bid: float
    our_ask: float
    best_bid: float
    best_ask: float
    edge_bps: float
    taker_fee: float
    """The token market's taker fee as the route pays it: the venue's class
    rate, with the configured KCS discount."""
    reason: str = ""


def taker_condition(
    route: object,
    pool: object,
    book: object,
    config: object,
    notional_usd: float,
    bridge_price_usd: float = 1.0,
    now: float = 0.0,
) -> TakerCondition:
    """The engine's own condition, evaluated exactly as the engine does.

    A bid that crosses the best ask means the token is cheaper on the
    exchange than the pool's price less the spread: buy there, sell on
    chain.  An ask that crosses the best bid is the reverse.  The bid is
    tested first, as in ``TokenBot``.
    """
    fees = venue_fees(route, config)
    empty = TakerCondition(
        direction="",
        reference=0.0,
        breakeven_bps=0.0,
        spread_bps=0.0,
        our_bid=0.0,
        our_ask=0.0,
        best_bid=getattr(book, "best_bid", 0.0),
        best_ask=getattr(book, "best_ask", 0.0),
        edge_bps=0.0,
        taker_fee=fees.cex_market_fee,
    )
    if route.strategy is not Strategy.TWO_POINT:
        empty.reason = "a triangular route needs a bridge leg on the exchange, which this runner does not place"
        return empty
    if not book.is_valid:
        empty.reason = "the exchange book is empty or crossed"
        return empty
    reference = reference_price_usd(route, pool, bridge_price_usd)
    if reference <= 0:
        empty.reason = "the pool has no price"
        return empty
    quantity = notional_usd / reference
    dex_slippage = slippage_exact(pool, quantity, Side.SELL_BASE)
    breakeven = breakeven_spread_bps(route, config, notional_usd, dex_slippage, 0.0, style="taker")
    spread = choose_spread_bps(route, config, notional_usd, dex_slippage, 0.0, style="taker")
    quote = build_quote(route, pool, bridge_price_usd, notional_usd, notional_usd, spread, now)
    bid_marketable, ask_marketable = quote_is_marketable(quote, book)
    if bid_marketable:
        direction = Direction.BUY_CEX_SELL_DEX
    elif ask_marketable:
        direction = Direction.BUY_DEX_SELL_CEX
    else:
        direction = ""
    edge = max(
        (book.best_bid / reference - 1.0) * 10_000.0,
        (1.0 - book.best_ask / reference) * 10_000.0,
    )
    condition = TakerCondition(
        direction=direction,
        reference=reference,
        breakeven_bps=breakeven,
        spread_bps=spread,
        our_bid=quote.bid_price,
        our_ask=quote.ask_price,
        best_bid=book.best_bid,
        best_ask=book.best_ask,
        edge_bps=edge,
        taker_fee=fees.cex_market_fee,
    )
    if not direction:
        condition.reason = (
            f"no gap: the book is {condition.best_bid:.8g} / {condition.best_ask:.8g} against the "
            f"pool's {reference:.8g}, and a taker cycle needs {spread:.1f} bps "
            f"(break-even {breakeven:.1f} + margin)"
        )
    return condition


# -- the executable price --------------------------------------------------------


def walk_bids(book: object, size: Decimal, floor: Decimal) -> tuple[Decimal, Decimal]:
    """Base sold and quote received selling ``size`` into bids at or above
    ``floor``: what an IOC sell limited at ``floor`` takes, and no more."""
    filled = received = Decimal(0)
    for level in book.bids:
        price = to_decimal(level.price)
        if price < floor or filled >= size:
            break
        take = min(size - filled, to_decimal(level.size))
        filled += take
        received += take * price
    return filled, received


def walk_asks(book: object, size: Decimal, ceiling: Decimal) -> tuple[Decimal, Decimal]:
    """Base bought and quote paid buying ``size`` from asks at or below
    ``ceiling``: what an IOC buy limited at ``ceiling`` takes."""
    filled = paid = Decimal(0)
    for level in book.asks:
        price = to_decimal(level.price)
        if price > ceiling or filled >= size:
            break
        take = min(size - filled, to_decimal(level.size))
        filled += take
        paid += take * price
    return filled, paid


@dataclass
class Executable:
    """One direction priced from what the venues would do now."""

    direction: str
    dex_quote: Decimal
    """Quote units the swap spends (a buy on chain) or returns (a sale)."""
    dex_base: Decimal
    """Base units the swap returns (a buy on chain) or spends (a sale)."""
    size: Decimal
    """Base units the hedge trades, on the exchange's increment."""
    limit: Decimal
    cex_filled: Decimal
    cex_quote: Decimal
    """Quote units the hedge receives (a sale) or pays (a buy), inside the limit."""
    cex_fee: Decimal
    gas_usd: float
    pnl_usd: float | None
    """``None`` when the hedge cannot fill in full: a P&L on the part the
    book can take would count a position left open as profit."""
    problem: str = ""

    def as_dict(self) -> dict:
        return {
            "direction": self.direction,
            "dex_quote": format_decimal(self.dex_quote),
            "dex_base": format_decimal(self.dex_base),
            "size": format_decimal(self.size),
            "limit": format_decimal(self.limit),
            "cex_filled": format_decimal(self.cex_filled),
            "cex_quote": format_decimal(self.cex_quote),
            "cex_fee": format_decimal(self.cex_fee),
            "gas_usd": round(self.gas_usd, 6),
            "pnl_usd": None if self.pnl_usd is None else round(self.pnl_usd, 6),
            "problem": self.problem,
        }


def executable(
    direction: str,
    *,
    dex_quote: Decimal,
    dex_base: Decimal,
    rules: SymbolRules,
    book: object,
    limit: Decimal,
    taker_fee: float,
    gas_usd: float,
    quote_usd: float = 1.0,
) -> Executable:
    """What this direction makes if both venues do what they now say.

    The swap's side comes from the quoter; the hedge's from the book, walked
    only to its limit, charged the class fee.  Anything the hedge would
    leave unfilled is a problem, not a smaller trade: a partial hedge is an
    open position.  Base the exchange's increment rounds off a buy on chain
    stays in the wallet and is left out of the P&L, which is conservative.
    """
    fee_rate = to_decimal(taker_fee)
    if direction == Direction.BUY_DEX_SELL_CEX:
        size = rules.round_size(dex_base)
        filled, cex_quote = walk_bids(book, size, limit)
        fee = cex_quote * fee_rate
        pnl = float(cex_quote - fee - dex_quote) * quote_usd - gas_usd
        side = "sell"
    elif direction == Direction.BUY_CEX_SELL_DEX:
        size = rules.round_size(dex_base)
        filled, cex_quote = walk_asks(book, size, limit)
        fee = cex_quote * fee_rate
        pnl = float(dex_quote - cex_quote - fee) * quote_usd - gas_usd
        side = "buy"
    else:
        raise ValueError(f"unknown direction {direction!r}")
    result = Executable(
        direction=direction,
        dex_quote=dex_quote,
        dex_base=dex_base,
        size=size,
        limit=limit,
        cex_filled=filled,
        cex_quote=cex_quote,
        cex_fee=fee,
        gas_usd=gas_usd,
        pnl_usd=pnl,
    )
    refusal = rules.refusal(size=size, price=limit)
    if refusal:
        result.problem = f"the hedge cannot be placed: {refusal}"
        result.pnl_usd = None
    elif filled < size:
        result.pnl_usd = None
        result.problem = (
            f"the book holds only {format_decimal(filled)} of {format_decimal(size)} "
            f"{rules.base_currency} inside the {side} limit {format_decimal(limit)}: "
            "the hedge would fill in part and leave a position"
        )
    return result


@dataclass
class Decision:
    trade: bool
    direction: str
    reason: str


def decide(
    condition: TakerCondition,
    executables: dict[str, Executable],
    min_profit_usd: float,
) -> Decision:
    """Trade only when the engine's condition and the executable price agree."""
    if not condition.direction:
        return Decision(False, "", condition.reason or "the taker condition is not met")
    priced = executables.get(condition.direction)
    if priced is None:
        return Decision(
            False,
            condition.direction,
            "the condition is met but the pool gave no executable quote for this direction",
        )
    if priced.problem:
        return Decision(False, condition.direction, priced.problem)
    if priced.pnl_usd is None or priced.pnl_usd < min_profit_usd:
        return Decision(
            False,
            condition.direction,
            f"the condition is met, but at the pool's quote and the book inside the hedge's "
            f"limit the cycle makes ${priced.pnl_usd or 0.0:,.2f}, under the ${min_profit_usd:,.2f} minimum",
        )
    return Decision(
        True,
        condition.direction,
        f"condition met and executable at ${priced.pnl_usd:,.2f} after fees and gas",
    )


# -- sizing ---------------------------------------------------------------------


def units_from_raw(raw: int, decimals: int) -> Decimal:
    """Raw integer amount to whole tokens, exactly."""
    return Decimal(raw).scaleb(-decimals)


def raw_from_units(units: Decimal, decimals: int) -> int:
    """Whole tokens to raw integer units, rounded down: never more than asked."""
    if units < 0:
        raise ValueError(f"negative amount {units}")
    with localcontext() as context:
        context.prec = _PRECISION
        return int(units.scaleb(decimals).to_integral_value(rounding=ROUND_FLOOR))


def quote_raw_for_usd(notional_usd: float, quote_usd: float, decimals: int) -> int:
    """Raw units of the quote token worth ``notional_usd``."""
    if not quote_usd > 0:
        raise ValueError("the quote token needs a positive dollar price")
    with localcontext() as context:
        context.prec = _PRECISION
        return raw_from_units(to_decimal(notional_usd) / to_decimal(quote_usd), decimals)


def sale_size(notional_usd: float, reference: float, rules: SymbolRules) -> Decimal:
    """Base units a sale on chain spends: the notional at the reference, on
    the exchange's increment, so the hedge buys back exactly this much."""
    if not reference > 0:
        raise ValueError("no reference price")
    with localcontext() as context:
        context.prec = _PRECISION
        return rules.round_size(to_decimal(notional_usd) / to_decimal(reference))


def min_out_raw(quoted_raw: int, slippage_bps: int) -> int:
    """The swap's minimum output, in integers from the quoter's integer."""
    if not 0 < slippage_bps <= 100:
        raise ValueError(f"slippage {slippage_bps} bps is outside 1-100")
    return quoted_raw * (10_000 - slippage_bps) // 10_000


# -- preflight ------------------------------------------------------------------


def gas_budget_wei(price_wei: int, approval_needed: bool) -> int:
    """What the chain's own currency must cover: the swap, and its approval
    when the allowance is short, at twice the current price."""
    units = SWAP_GAS_BUDGET + (APPROVAL_GAS_BUDGET if approval_needed else 0)
    return units * price_wei * GAS_PRICE_HEADROOM


def evm_problems(
    *,
    token_symbol: str,
    held_raw: int,
    needed_raw: int,
    token_decimals: int,
    native_symbol: str,
    held_native_wei: int,
    needed_native_wei: int,
) -> list[str]:
    """Why the wallet cannot fund this swap, or an empty list."""
    problems: list[str] = []
    if held_raw < needed_raw:
        problems.append(
            f"the wallet holds {format_decimal(units_from_raw(held_raw, token_decimals))} "
            f"{token_symbol}; the swap spends {format_decimal(units_from_raw(needed_raw, token_decimals))}"
        )
    if held_native_wei < needed_native_wei:
        problems.append(
            f"the wallet holds {format_decimal(units_from_raw(held_native_wei, 18))} "
            f"{native_symbol} for gas; the swap and its approval are budgeted "
            f"{format_decimal(units_from_raw(needed_native_wei, 18))}"
        )
    return problems


def cex_needs(
    direction: str, rules: SymbolRules, size: Decimal, limit: Decimal, taker_fee: float
) -> dict[str, Decimal]:
    """What the exchange account must hold for the hedge to go through.

    A sale needs the base, with headroom for a delivery above the quote; a
    buy needs the quote at the limit, plus the fee.
    """
    if direction == Direction.BUY_DEX_SELL_CEX:
        return {rules.base_currency: _ceil(size * (1 + HEDGE_BALANCE_HEADROOM), rules.base_increment)}
    if direction == Direction.BUY_CEX_SELL_DEX:
        funds = size * limit * (1 + to_decimal(taker_fee))
        return {rules.quote_currency: _ceil(funds, rules.quote_increment)}
    raise ValueError(f"unknown direction {direction!r}")


def _ceil(value: Decimal, increment: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = _PRECISION
        return (value / increment).to_integral_value(rounding=ROUND_CEILING) * increment


# -- confirmation ---------------------------------------------------------------


def confirmation_phrase(token: str, notional_usd: float) -> str:
    """What the operator types to let the cycle reach the step that would send."""
    return f"{token.upper()} {notional_usd:.2f}"


def confirmed(phrase: str, answer: str | None) -> bool:
    """Exactly the phrase, ignoring surrounding space; anything else is a no."""
    return answer is not None and answer.strip() == phrase


def repriced_problem(direction: str, decision_now: Decision, forced: bool) -> str:
    """Why a cycle decided before the confirmation must not be sent now, or "".

    The cycle is priced again on the book and the pool as they are at send
    time; the decision there must still be to trade, in the same direction.
    A rehearsal of a refused cycle (``forced``) is carried through regardless:
    it sends nothing, and its point is to show the path.
    """
    if forced:
        return ""
    if not decision_now.trade:
        return f"priced again on the market at send time it no longer trades: {decision_now.reason}"
    if decision_now.direction != direction:
        return (f"priced again, the market now points the other way ({decision_now.direction or 'neither'}), "
                f"not {direction}")
    return ""


def short_of(needs: dict[str, Decimal], held: dict[str, Decimal]) -> str:
    """What the exchange account lacks for the hedge as priced now, or ""."""
    missing = [f"{currency} {format_decimal(amount)} needed, {format_decimal(held.get(currency, Decimal(0)))} held"
               for currency, amount in needs.items() if held.get(currency, Decimal(0)) < amount]
    return "; ".join(missing)


def staleness(decided_at: float, now: float, max_age: float = DECISION_MAX_AGE_S) -> str:
    """Why a decision is too old to act on, or ``""``.

    A person reading the plan takes seconds; the gaps this project measured
    close in two.  The swap is simulated again before it is signed, so its
    own leg is protected, but the hedge's limit was set from the book at the
    decision.  Past ``max_age`` the whole cycle is decided again instead.
    """
    age = now - decided_at
    if age > max_age:
        return f"the decision is {age:.0f} s old, past the {max_age:.0f} s it is good for: run again"
    return ""


# -- reconciliation -------------------------------------------------------------


FEE_CURRENCIES = ("KCS",)
"""Currencies the exchange can charge a fee in besides the market's own.

The decision prices the taker fee with the KCS discount
(``config.fees.holds_kcs``), and KuCoin takes a discounted fee in KCS.
Unpriced, a KCS fee made every completed cycle unbookable and halted it;
untracked, the reconciliation expected a KCS balance nobody had read."""


def _ticker_mid(row: dict) -> float:
    try:
        return 0.5 * (float(row.get("buy")) + float(row.get("sell")))
    except (TypeError, ValueError):
        return 0.0


def cycle_prices(
    tickers: dict[str, dict], native_symbol: str, quote_symbol: str
) -> dict[str, float]:
    """Dollars per unit of every currency a cycle's costs can be paid in.

    The chain's gas token and every fee currency at the mid of its USDT
    market, from the tickers the decision was made on; the quote currency
    at 1.0, since only dollar-quoted markets are traded.  A currency whose
    ticker is unreadable is left out, not priced at zero: a fee charged in
    it then halts as unbookable instead of being booked as free.
    """
    prices = {quote_symbol: 1.0}
    for currency in (native_symbol, *FEE_CURRENCIES):
        if currency and currency not in prices:
            mid = _ticker_mid(tickers.get(f"{currency}-USDT") or {})
            if mid > 0:
                prices[currency] = mid
    return prices


def kucoin_currencies(base_symbol: str, quote_symbol: str) -> tuple[str, ...]:
    """The exchange balances a cycle can move: the market's two and its fees'."""
    return tuple(dict.fromkeys((base_symbol, quote_symbol, *FEE_CURRENCIES)))


def expected_after(
    before: dict[str, Decimal],
    outcome: object,
    *,
    amount_in_raw: int,
    buys_base: bool,
    base_symbol: str,
    quote_symbol: str,
    native_symbol: str,
    base_decimals: int,
    quote_decimals: int,
) -> tuple[dict[str, Decimal], str]:
    """Each balance as it should stand after ``outcome``, or why it cannot be said.

    The wallet loses what the swap spent and the gas of everything mined for
    it, and gains what it measurably delivered.  The exchange account moves
    by the hedge's own reported size, funds and fee.  An outcome that is not
    known -- a swap or a hedge that may or may not have happened, a delivery
    not measured -- has no expected balance, and says so.
    """
    expected = dict(before)

    def move(key: str, amount: Decimal) -> None:
        expected[key] = expected.get(key, Decimal(0)) + amount

    dex = getattr(outcome, "dex", None)
    if dex is not None:
        if dex.unknown:
            return {}, "the swap's outcome is unknown, so no balance can be expected"
        move(f"wallet {native_symbol}", -units_from_raw(dex.total_gas_wei, 18))
        if dex.sent and dex.succeeded:
            spent, got = (quote_symbol, base_symbol) if buys_base else (base_symbol, quote_symbol)
            spent_decimals, got_decimals = (
                (quote_decimals, base_decimals) if buys_base else (base_decimals, quote_decimals)
            )
            move(f"wallet {spent}", -units_from_raw(amount_in_raw, spent_decimals))
            if dex.delivered_out_raw is None:
                return {}, "what the swap delivered was not measured"
            move(f"wallet {got}", units_from_raw(dex.delivered_out_raw, got_decimals))
    if getattr(outcome, "hedge_unknown", False):
        return {}, "the hedge may or may not exist, so no exchange balance can be expected"
    fill = getattr(outcome, "fill", None) or {}
    if getattr(outcome, "cex_order_id", "") and not fill:
        return {}, "the hedge was placed and its fill is unknown"
    if fill:
        size = to_decimal(str(fill.get("dealSize") or "0"))
        funds = to_decimal(str(fill.get("dealFunds") or "0"))
        fee = to_decimal(str(fill.get("fee") or "0"))
        fee_currency = str(fill.get("feeCurrency") or quote_symbol).upper()
        side = str(fill.get("side") or ("sell" if buys_base else "buy")).lower()
        if side == "sell":
            move(f"kucoin {base_symbol}", -size)
            move(f"kucoin {quote_symbol}", funds)
        else:
            move(f"kucoin {base_symbol}", size)
            move(f"kucoin {quote_symbol}", -funds)
        move(f"kucoin {fee_currency}", -fee)
    return expected, ""


QUOTE_TOLERANCE = Decimal("0.01")
"""How far the exchange's dollar balance may be from the books: a cent."""

KCS_TOLERANCE = Decimal("0.0001")
"""How far the exchange's KCS balance may be from the books, in KCS: about
a tenth of a cent, above KuCoin's own rounding of a fee."""

KCS_CONVERSION_TOLERANCE = Decimal("0.05")
"""How far a rebate paid in KCS may be from 20% of the reported fee at our KCS
price: KuCoin converts at its own price of the moment, not our ticker's."""

KCS_FEE_SHARE_LOW = Decimal("0.30")
KCS_FEE_SHARE_HIGH = Decimal("1.05")
"""The range of the reported fee's value a fee paid in KCS is accepted at.
KuCoin's help page says 80%; the first live fill paid 56% (2026-10-01)."""


def cycle_tolerances(
    *,
    base_symbol: str,
    quote_symbol: str,
    native_symbol: str,
    base_decimals: int,
    quote_decimals: int,
    base_increment: Decimal,
    gas_allowance_wei: int,
) -> dict[str, Decimal]:
    """How far each balance may be from the books after one cycle, absolutely.

    Sized to the cycle, not the balance: 2% of each balance passed a
    doubled fee, $1.50 missing, and on a $4,000 account a whole missing
    hedge.  The wallet's tokens move by exact integers, so one raw unit;
    its gas coin by the receipts' gas plus an allowance for what a receipt
    does not show (an L2's data fee); the exchange's base by one size
    step, its quote by a cent, KCS by a tenth of a cent.
    """
    return {
        f"wallet {base_symbol}": Decimal(1).scaleb(-base_decimals),
        f"wallet {quote_symbol}": Decimal(1).scaleb(-quote_decimals),
        f"wallet {native_symbol}": units_from_raw(gas_allowance_wei, 18),
        f"kucoin {base_symbol}": to_decimal(base_increment),
        f"kucoin {quote_symbol}": QUOTE_TOLERANCE,
        "kucoin KCS": KCS_TOLERANCE,
    }


def kcs_fee_reading(
    expected: dict[str, Decimal],
    outcome: object,
    *,
    base_symbol: str,
    quote_symbol: str,
    cex_price: float,
    prices_usd: dict[str, float],
    kcs_discount: float,
) -> tuple[dict[str, Decimal], dict[str, Decimal]] | None:
    """The balances if KuCoin took the fee in KCS, as its help page says it does.

    With "Pay Fees with KCS" on, KuCoin records each fill's fee in the
    market's currency, deducts the discounted fee in KCS and rebates the
    original: "the 1.00 USDT fee, the 0.80 USDT deduction in KCS, and the
    1.00 USDT rebate" (kucoin.com/support/30380295503769).  So the fill's
    ``fee`` may be the undiscounted fee in USDT while USDT does not fall by
    it and KCS falls instead.  Not yet seen on a real fill, so it is an
    alternative reading of the same cycle, with the tolerance on KCS
    widened for KuCoin's conversion price; ``None`` when it does not apply.
    """
    fill = getattr(outcome, "fill", None) or {}
    if not fill or "kucoin KCS" not in expected:
        return None
    fee = to_decimal(str(fill.get("fee") or "0"))
    currency = str(fill.get("feeCurrency") or quote_symbol).upper()
    kcs_usd = prices_usd.get("KCS") or 0.0
    if fee <= 0 or currency == "KCS" or not kcs_usd > 0:
        return None
    if currency == quote_symbol.upper():
        fee_usd = fee * to_decimal(prices_usd.get(quote_symbol) or 1.0)
    elif currency == base_symbol.upper():
        fee_usd = fee * to_decimal(cex_price) * to_decimal(prices_usd.get(quote_symbol) or 1.0)
    else:
        return None
    key = f"kucoin {currency}"
    if key not in expected:
        return None
    # The first live fill (2026-10-01) took 0.00203928 KCS for a 0.026827524
    # USDT fee at a KCS price of 7.38: 56% of the fee, not the 80% the help
    # page states. So any KCS deduction from KCS_FEE_SHARE_LOW to
    # KCS_FEE_SHARE_HIGH of the fee's value is accepted; the market's own
    # legs are still held to a size step and a cent.
    full_kcs = fee_usd / to_decimal(kcs_usd)
    low, high = full_kcs * KCS_FEE_SHARE_LOW, full_kcs * KCS_FEE_SHARE_HIGH
    reading = dict(expected)
    reading[key] = reading[key] + fee
    reading["kucoin KCS"] = reading["kucoin KCS"] - (low + high) / 2
    widened = {"kucoin KCS": KCS_TOLERANCE + (high - low) / 2}
    return reading, widened


def kcs_rebate_reading(
    expected: dict[str, Decimal],
    outcome: object,
    *,
    base_symbol: str,
    quote_symbol: str,
    cex_price: float,
    prices_usd: dict[str, float],
    kcs_discount: float,
) -> tuple[dict[str, Decimal], dict[str, Decimal]] | None:
    """The balances if KuCoin charged the whole fee in the market's currency
    and paid the discount back in KCS.

    The same help page also says it this way: "the 20% discount is offered in
    rebate.  For instance, if your trading fee was 1.00 USDT paid using KCS,
    you'll receive 0.20 USDT back in KCS" (kucoin.com/support/30380295503769).
    The two descriptions disagree and neither has been seen on a real fill, so
    the reconciliation accepts either; ``None`` when this one does not apply.
    """
    fill = getattr(outcome, "fill", None) or {}
    if not fill or "kucoin KCS" not in expected:
        return None
    fee = to_decimal(str(fill.get("fee") or "0"))
    currency = str(fill.get("feeCurrency") or quote_symbol).upper()
    kcs_usd = prices_usd.get("KCS") or 0.0
    if fee <= 0 or currency == "KCS" or not kcs_usd > 0:
        return None
    if currency == quote_symbol.upper():
        fee_usd = fee * to_decimal(prices_usd.get(quote_symbol) or 1.0)
    elif currency == base_symbol.upper():
        fee_usd = fee * to_decimal(cex_price) * to_decimal(prices_usd.get(quote_symbol) or 1.0)
    else:
        return None
    rebate_kcs = fee_usd * to_decimal(kcs_discount) / to_decimal(kcs_usd)
    reading = dict(expected)
    reading["kucoin KCS"] = reading["kucoin KCS"] + rebate_kcs
    widened = {"kucoin KCS": KCS_TOLERANCE + rebate_kcs * KCS_CONVERSION_TOLERANCE}
    return reading, widened


def reconcile_cycle(
    expected: dict[str, Decimal],
    actual: dict[str, Decimal],
    tolerances: dict[str, Decimal],
    alternatives: list[tuple[str, dict[str, Decimal], dict[str, Decimal]]] = (),
) -> tuple[list[str], str]:
    """Each balance against the books, absolutely; (differences, reading).

    ``expected`` is the books as the venues reported the cycle; each of
    ``alternatives`` is another way the same cycle can legitimately show
    (name, balances, widened tolerances) -- a fee paid in KCS.  Empty
    differences and the name of the reading that matched, or the
    differences against the books as reported.  A balance expected and not
    read is a difference: an unread venue is not an agreeing one.
    """
    readings = [("as reported", expected, {})] + list(alternatives)
    first: list[str] = []
    for name, wanted, widened in readings:
        limits = {**tolerances, **widened}
        problems = []
        for asset in sorted(set(wanted) | set(actual)):
            if asset not in actual:
                problems.append(f"{asset}: expected {format_decimal(wanted[asset])}, not read")
                continue
            want = wanted.get(asset, Decimal(0))
            have = actual[asset]
            allowed = limits.get(asset, Decimal(0))
            if abs(have - want) > allowed:
                problems.append(
                    f"{asset}: expected {format_decimal(want)}, venue reports "
                    f"{format_decimal(have)} (off by {format_decimal(have - want)}, "
                    f"allowed {format_decimal(allowed)})"
                )
        if not problems:
            return [], name
        if not first:
            first = problems
    return first, ""


# -- the record -----------------------------------------------------------------


def append_record(path: Path, record: dict) -> None:
    """One JSON line, flushed: the live log is read by hand after every cycle."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, default=str) + "\n")
        handle.flush()
