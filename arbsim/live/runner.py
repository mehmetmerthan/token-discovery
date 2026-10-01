"""The live loop: one route watched every second, traded whenever the decision says so.

``scripts/live_run.py`` builds the pieces and hands them to ``LiveLoop``; this
module holds the loop and its arithmetic, so each part can be tested without a
chain or an exchange.

*The decision* is ``live_once``'s, on the same functions: the engine's taker
condition on the websocket book and the pool's price, then the cycle priced
from the pool's quoter for the exact amount and the book walked only to the
hedge's limit (``arbsim.live.once``).  Both must agree.  There is no second
pricing at send time because there is no person in between.  The book a
decision uses must have changed within ``max_book_age_s``; an older one (a
quiet market, or a stream that stopped updating) is read again over REST and
the decision taken again on it.  From the decision the swap still takes about
seven chain reads before it is sent, and the hedge waits for its receipt: the
swap's own minimum and the hedge's limit are what bound the moves in between.

*The operator confirms the session, not each cycle.*  ``live_run`` prints the
route, the caps, the balances and anything it will buy or approve, and asks
for one typed phrase; ``arming_gate`` then decides, once, whether the traders
are built armed.  From there the loop trades within the rails until a stop:

* ``--max-cycles`` cycles have been carried out;
* ``--hours`` have passed;
* the rails halt: the daily loss limit, an exposure (a hedge that did not
  fill, a transaction of unknown fate), a reconciliation that disagrees, or
  the ``KILL`` file the operator can create at any time;
* the operator presses Ctrl+C (the loop finishes the step it is on first);
* too many cycles in a row were refused before anything was sent.

*Funding is checked per direction.*  A cycle that buys on chain spends the
wallet's USDT and sells the token held on KuCoin; one that sells on chain
spends the wallet's token and buys on KuCoin with USDT.  Nothing moves money
between the venues: a direction the balances cannot fund is skipped, and
cycles in opposite directions refill each other.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Callable

from . import journal
from .cycle import HEDGE_HEADROOM, Direction
from .evm_trade import SwapPlan, UnsafePlan
from .journal import book_fields
from .kucoin_trade import SymbolRules, format_decimal, to_decimal
from .once import (
    Decision,
    Executable,
    TakerCondition,
    append_record,
    cex_needs,
    cycle_tolerances,
    decide,
    executable,
    expected_after,
    gas_budget_wei,
    kcs_fee_reading,
    kcs_rebate_reading,
    min_out_raw,
    quote_raw_for_usd,
    raw_from_units,
    reconcile_cycle,
    sale_size,
    short_of,
    taker_condition,
    units_from_raw,
)

LOG_NAME = "live_run.jsonl"

MAX_REFUSALS_IN_A_ROW = 20
"""Cycles refused before anything was sent, in a row, after which the loop
stops: something about the route is wrong, and retrying it every few
seconds only spends the day's order count."""

KCS_FEE_READING = "the fee paid in KCS"
"""The reconciliation's name for KuCoin taking the hedge's fee in KCS, the
USDT fee rebated: what the first live fill showed (2026-10-01)."""

MAX_READ_ERRORS_IN_A_ROW = 120
"""Failed market reads in a row (about two minutes at one a second) after
which the loop stops rather than watching a market it cannot see."""

POSITION_CAP_CYCLES = 2
"""The token held on both venues together is capped at this many hedges' worth:
one on KuCoin for a cycle that buys on chain, one in the wallet for a cycle
that sells there."""

INVENTORY_PRICE_ROOM = Decimal("1.03")
"""The sale inventory is sized for the notional at the pool's price less 3%:
a cheaper pool buys more tokens for the same dollars, and the hedge sells
all of them."""


# -- the route, fixed for the session ------------------------------------------------


@dataclass
class RouteSetup:
    """Everything about the route that does not change while the loop runs."""

    route: object
    """The discovery route (``TwoPointRoute``): its pool snapshot and gas figure."""
    symbol: str
    chain: str
    dex: str
    pool: str
    base: str
    quote: str
    base_symbol: str
    quote_symbol: str
    native: str
    kind: str
    fee_bps: float | None
    stable: bool | None
    factory: str
    """The pool's factory as its identity reports it (for the quoter)."""
    pool_factory: str
    """``factory()`` read from the pool (for the router's verification)."""
    base_decimals: int
    quote_decimals: int
    rules: SymbolRules

    def sides(self, direction: str) -> tuple[str, str, int, int, str, str]:
        """(token in, token out, decimals in, decimals out, symbol in, symbol out)."""
        if direction == Direction.BUY_DEX_SELL_CEX:
            return (self.quote, self.base, self.quote_decimals, self.base_decimals,
                    self.quote_symbol, self.base_symbol)
        if direction == Direction.BUY_CEX_SELL_DEX:
            return (self.base, self.quote, self.base_decimals, self.quote_decimals,
                    self.base_symbol, self.quote_symbol)
        raise ValueError(f"unknown direction {direction!r}")


@dataclass
class Settings:
    notional: float
    slippage_bps: int = 50
    margin_bps: float = 25.0
    min_profit_usd: float = 0.0
    max_cycles: int = 10
    until: float = float("inf")
    """Wall-clock time after which no new cycle starts."""
    interval_s: float = 1.0
    cooldown_s: float = 10.0
    observe_s: float = 20.0
    heartbeat_s: float = 10.0
    refresh_s: float = 60.0
    """How often idle balances are read again, so a cycle starts from fresh ones."""
    max_book_age_s: float = 3.0
    """A decision to trade on a book that has not changed for longer is taken
    again on a REST snapshot: the stream may have stopped updating it."""
    kcs_discount: float = 0.2
    check_cex_funds: bool = True
    force_direction: str = ""
    """Dry runs only: carry a cycle through in this direction whatever the
    decision, so the whole path can be inspected on a quiet market."""


@dataclass
class Opportunity:
    """One direction, priced on one snapshot, and the decision on it."""

    direction: str
    condition: TakerCondition
    decision: Decision
    priced: Executable
    amount_in_raw: int
    quoted_out_raw: int
    limit: Decimal
    cex_price: float
    book: object
    book_age: float
    book_source: str
    reading: object
    decided_at: float
    forced: bool = False


async def price_opportunity(
    setup: RouteSetup,
    config: object,
    settings: Settings,
    book: object,
    reading: object,
    quote_out: Callable,
    *,
    now: float,
    book_age: float = 0.0,
    book_source: str = "",
    force_direction: str = "",
) -> tuple[TakerCondition, Opportunity | None]:
    """The engine's condition on this snapshot and, when it points a way, that
    direction priced from the pool's quoter and the book inside the hedge's limit.

    ``quote_out(direction, amount_in_raw)`` asks the pool's quoter; it is
    called only when the condition is met (or a rehearsal forces a direction),
    so a quiet market costs one pool read a second and nothing more.
    """
    snapshot = setup.route.pool.repriced(
        price_native=reading.price_native, reserve_base=reading.reserve_base,
        reserve_quote=reading.reserve_quote, observed_at=reading.observed_at, fee_bps=setup.fee_bps,
    )
    condition = taker_condition(replace(setup.route, pool=snapshot), snapshot.to_pool(), book, config,
                                settings.notional, now=now)
    direction = force_direction or condition.direction
    if not direction:
        return condition, None
    margin = to_decimal(settings.margin_bps) / Decimal(10_000)
    rules = setup.rules
    if direction == Direction.BUY_DEX_SELL_CEX:
        amount_in = quote_raw_for_usd(settings.notional, 1.0, setup.quote_decimals)
        out = await quote_out(direction, amount_in)
        if not out:
            return condition, None
        cex_price = book.best_bid
        limit = rules.round_price(to_decimal(cex_price) * (1 - margin), "sell")
        priced = executable(
            direction, dex_quote=units_from_raw(amount_in, setup.quote_decimals),
            dex_base=units_from_raw(out, setup.base_decimals), rules=rules, book=book, limit=limit,
            taker_fee=condition.taker_fee, gas_usd=setup.route.gas_usd,
        )
    else:
        reference = condition.reference or snapshot.price_usd
        size = sale_size(settings.notional, reference, rules)
        amount_in = raw_from_units(size, setup.base_decimals)
        if amount_in <= 0:
            return condition, None
        out = await quote_out(direction, amount_in)
        if not out:
            return condition, None
        cex_price = book.best_ask
        limit = rules.round_price(to_decimal(cex_price) * (1 + margin), "buy")
        priced = executable(
            direction, dex_quote=units_from_raw(out, setup.quote_decimals), dex_base=size, rules=rules,
            book=book, limit=limit, taker_fee=condition.taker_fee, gas_usd=setup.route.gas_usd,
        )
    decision = decide(condition, {direction: priced}, settings.min_profit_usd)
    forced = bool(force_direction)
    if forced:
        decision = Decision(True, direction, f"REHEARSAL, carried through as {direction} (the decision: "
                                             f"{'trade' if decision.trade else decision.reason})")
    return condition, Opportunity(
        direction=direction, condition=condition, decision=decision, priced=priced, amount_in_raw=amount_in,
        quoted_out_raw=int(out), limit=limit, cex_price=cex_price, book=book, book_age=book_age,
        book_source=book_source, reading=reading, decided_at=now, forced=forced,
    )


def funding_problem(
    setup: RouteSetup,
    opp: Opportunity,
    balances: dict[str, Decimal],
    gas_needed: Decimal,
    *,
    check_cex: bool = True,
) -> str:
    """Why the balances cannot fund this direction now, or ""."""
    _, _, decimals_in, _, symbol_in, _ = setup.sides(opp.direction)
    problems = []
    spends = units_from_raw(opp.amount_in_raw, decimals_in)
    held = balances.get(f"wallet {symbol_in}", Decimal(0))
    if held < spends:
        problems.append(f"the wallet holds {format_decimal(held)} {symbol_in}, the swap spends {format_decimal(spends)}")
    gas_held = balances.get(f"wallet {setup.native}", Decimal(0))
    if gas_held < gas_needed:
        problems.append(f"the wallet holds {format_decimal(gas_held)} {setup.native} for gas, "
                        f"{format_decimal(gas_needed)} budgeted")
    if check_cex:
        needs = cex_needs(opp.direction, setup.rules, opp.priced.size, opp.limit, opp.condition.taker_fee)
        short = short_of(needs, {c: balances.get(f"kucoin {c}", Decimal(0)) for c in needs})
        if short:
            problems.append(f"KuCoin: {short}")
    return "; ".join(problems)


@dataclass
class InventoryPlan:
    """What the exchange must hold to hedge a buy on chain, and what to buy there."""

    needed: Decimal
    held: Decimal
    """On KuCoin."""
    buy_size: Decimal
    limit: Decimal
    cost: Decimal
    """Quote the buy can spend at most, fee included."""
    problem: str = ""
    wallet_held: Decimal = Decimal(0)
    note: str = ""
    """Why nothing is bought although KuCoin holds less than ``needed``."""

    @property
    def position(self) -> Decimal:
        """The token held on both venues together: the position whose price moves are the operator's."""
        return self.held + self.wallet_held


def inventory_plan(
    setup: RouteSetup,
    settings: Settings,
    balances: dict[str, Decimal],
    reference: float,
    best_ask: float,
    taker_fee: float,
) -> InventoryPlan:
    """The token KuCoin must hold for a cycle that buys on chain and sells
    there, and the buy that tops it up from the account's USDT.

    The hedge sells whatever the swap delivers: the notional at the pool's
    price, more if the pool is cheaper when the cycle comes (3% room), plus
    the delivery headroom the preflight always asks for.  The buy is an IOC
    limit ``--margin-bps`` above the best ask, like every order here.

    The position is capped at one hedge's worth *on each venue* -- KuCoin's
    for a cycle that buys on chain, the wallet's for one that sells there --
    so both directions can be funded and the total stays bounded.  A cycle
    that buys on chain moves the token from KuCoin to the wallet, so under
    one-way flow KuCoin runs short while the wallet fills up; buying
    KuCoin's shortfall again every session without a cap would grow an
    unhedged position the loss limit never sees (review, 2026-09-29).  The
    first cap, one hedge's worth across both venues, left KuCoin unable to
    hedge whenever the wallet held the other direction's share (live
    session, 2026-09-30).
    """
    rules = setup.rules
    base_size = sale_size(settings.notional, reference, rules) * INVENTORY_PRICE_ROOM
    needed = cex_needs(Direction.BUY_DEX_SELL_CEX, rules, base_size, Decimal(0), taker_fee)[rules.base_currency]
    held = balances.get(f"kucoin {setup.base_symbol}", Decimal(0))
    wallet = balances.get(f"wallet {setup.base_symbol}", Decimal(0))
    if held >= needed:
        return InventoryPlan(needed=needed, held=held, buy_size=Decimal(0), limit=Decimal(0), cost=Decimal(0),
                             wallet_held=wallet)
    shortfall = min(needed - held, POSITION_CAP_CYCLES * needed - held - wallet)
    if shortfall <= 0:
        return InventoryPlan(
            needed=needed, held=held, buy_size=Decimal(0), limit=Decimal(0), cost=Decimal(0), wallet_held=wallet,
            note=(f"the position is already {format_decimal(held + wallet)} {setup.base_symbol} "
                  f"({format_decimal(wallet)} in the wallet), the cap of {POSITION_CAP_CYCLES} cycles' worth, so "
                  f"none is bought: cycles that buy on chain wait until one that sells on chain moves "
                  f"{setup.base_symbol} back to KuCoin"),
        )
    margin = to_decimal(settings.margin_bps) / Decimal(10_000)
    limit = rules.round_price(to_decimal(best_ask) * (1 + margin), "buy")
    increment = rules.base_increment
    buy_size = (shortfall / increment).to_integral_value(rounding=ROUND_CEILING) * increment
    buy_size = max(buy_size, rules.base_min_size)
    cost = buy_size * limit * (1 + to_decimal(taker_fee))
    plan = InventoryPlan(needed=needed, held=held, buy_size=buy_size, limit=limit, cost=cost, wallet_held=wallet)
    usdt = balances.get(f"kucoin {setup.quote_symbol}", Decimal(0))
    refusal = rules.refusal(size=buy_size, price=limit)
    if refusal:
        plan.problem = f"the buy cannot be placed: {refusal}"
    elif usdt < cost:
        plan.problem = (f"KuCoin holds {format_decimal(usdt)} {setup.quote_symbol}; buying "
                        f"{format_decimal(buy_size)} {setup.base_symbol} needs {format_decimal(cost)}")
    return plan


def reconcile(
    setup: RouteSetup,
    before: dict[str, Decimal],
    after: dict[str, Decimal],
    outcome: object,
    opp: Opportunity,
    *,
    prices: dict[str, float],
    gas_price_wei: int,
    kcs_discount: float,
) -> tuple[list[str], str]:
    """Both venues' balances against what the cycle reports, as ``live_once`` does."""
    buys = opp.direction == Direction.BUY_DEX_SELL_CEX
    expected, unknown = expected_after(
        before, outcome, amount_in_raw=opp.amount_in_raw, buys_base=buys, base_symbol=setup.base_symbol,
        quote_symbol=setup.quote_symbol, native_symbol=setup.native, base_decimals=setup.base_decimals,
        quote_decimals=setup.quote_decimals,
    )
    if unknown:
        return [unknown], ""
    tolerances = cycle_tolerances(
        base_symbol=setup.base_symbol, quote_symbol=setup.quote_symbol, native_symbol=setup.native,
        base_decimals=setup.base_decimals, quote_decimals=setup.quote_decimals,
        base_increment=setup.rules.base_increment, gas_allowance_wei=gas_budget_wei(gas_price_wei, True),
    )
    # With "Pay Fees with KCS" on, KuCoin's help page describes the fee two
    # ways, and neither has been seen on a real fill: each is accepted.
    # "kucoin KCS" is the Trading and Funding accounts together, since the
    # page also says the KCS may come from either (live_run's Venues).
    alternatives = []
    for name, build in ((KCS_FEE_READING, kcs_fee_reading),
                        ("the fee paid in full, the discount rebated in KCS", kcs_rebate_reading)):
        reading = build(expected, outcome, base_symbol=setup.base_symbol, quote_symbol=setup.quote_symbol,
                        cex_price=opp.cex_price, prices_usd=prices, kcs_discount=kcs_discount)
        if reading is not None:
            alternatives.append((name, *reading))
    return reconcile_cycle(expected, after, tolerances, alternatives)


# -- what the session did to the money, apart from what the price did ---------------------


@dataclass
class PortfolioSnapshot:
    """Every asset the strategy holds, on both venues together, and its price."""

    t: float
    holdings: dict[str, Decimal]
    marks: dict[str, float]
    """Dollars per unit: the token at KuCoin's mid (the pool's price without a
    book), USDT at 1, the gas coin and KCS at their KuCoin tickers."""
    token_mark_source: str = ""

    @property
    def value(self) -> float:
        return sum(float(q) * (self.marks.get(a) or 0.0) for a, q in self.holdings.items())

    def as_dict(self) -> dict:
        return {"t": self.t, "holdings": {a: str(q) for a, q in self.holdings.items()}, "marks": self.marks,
                "value_usd": round(self.value, 6), "token_mark_source": self.token_mark_source,
                "unpriced": sorted(a for a, q in self.holdings.items() if q and not self.marks.get(a))}


def portfolio(setup: RouteSetup, balances: dict[str, Decimal], book: object | None, pool_price: float | None,
              prices: dict[str, float], t: float) -> PortfolioSnapshot:
    """The holdings of both venues, asset by asset, with a dollar mark on each."""
    def held(*keys: str) -> Decimal:
        return sum((balances.get(key, Decimal(0)) for key in keys), Decimal(0))

    holdings = {
        setup.base_symbol: held(f"wallet {setup.base_symbol}", f"kucoin {setup.base_symbol}"),
        setup.quote_symbol: held(f"wallet {setup.quote_symbol}", f"kucoin {setup.quote_symbol}"),
        setup.native: held(f"wallet {setup.native}"),
    }
    if "kucoin KCS" in balances:
        holdings["KCS"] = held("kucoin KCS")
    if book is not None and getattr(book, "best_bid", 0) and getattr(book, "best_ask", 0):
        token, source = 0.5 * (book.best_bid + book.best_ask), "KuCoin mid"
    elif pool_price:
        token, source = float(pool_price), "pool"
    else:
        token, source = 0.0, "none"
    marks = {setup.base_symbol: token, setup.quote_symbol: prices.get(setup.quote_symbol, 1.0),
             setup.native: prices.get(setup.native, 0.0), "KCS": prices.get("KCS", 0.0)}
    return PortfolioSnapshot(t=t, holdings=holdings, marks=marks, token_mark_source=source)


def decompose(start: PortfolioSnapshot, end: PortfolioSnapshot, booked_pnl_usd: float) -> dict:
    """The change in the money split exactly in two, and the trading part checked
    against what the cycles booked.

    * ``price_effect``: what the prices did to what is held at the end,
      ``sum(q_end * (p_end - p_start))`` -- the token's price moving against
      the inventory, with nothing traded.
    * ``trading_effect``: what the holdings did, valued at the start's prices,
      ``sum((q_end - q_start) * p_start)`` -- the arbitrage, its fees and gas,
      with the price held still.
    * the two add up to the change in value exactly;
    * ``outside_cycles``: the trading effect less what the cycles booked
      (fees paid in KCS at a discount, gas of refused swaps, rounding, money
      moved in or out by hand while it ran).
    """
    assets = sorted(set(start.holdings) | set(end.holdings))
    rows = {}
    for asset in assets:
        q0, q1 = float(start.holdings.get(asset, 0)), float(end.holdings.get(asset, 0))
        p0, p1 = start.marks.get(asset) or 0.0, end.marks.get(asset) or 0.0
        rows[asset] = {"held_start": q0, "held_end": q1, "mark_start": p0, "mark_end": p1,
                       "price_effect": q1 * (p1 - p0), "trading_effect": (q1 - q0) * p0}
    price = sum(row["price_effect"] for row in rows.values())
    trading = sum(row["trading_effect"] for row in rows.values())
    return {
        "value_start": start.value, "value_end": end.value, "change": end.value - start.value,
        "price_effect": price, "trading_effect": trading, "booked_by_cycles": booked_pnl_usd,
        "outside_cycles": trading - booked_pnl_usd, "assets": rows,
        "hours": (end.t - start.t) / 3600.0, "start": start.as_dict(), "end": end.as_dict(),
    }


def portfolio_lines(split: dict, token: str) -> list[str]:
    """``decompose``'s split as the operator reads it."""
    if not split:
        return ["  portfolio: not valued (a balance or a price could not be read at one end)"]
    row = split["assets"].get(token, {})

    def usd(x: float) -> str:
        return f"-${abs(x):,.4f}" if x < 0 else f"+${x:,.4f}"

    return [
        f"  portfolio on both venues: ${split['value_start']:,.4f} -> ${split['value_end']:,.4f} "
        f"({usd(split['change'])}) over {split['hours']:.2f} h",
        f"    from prices (the holdings marked again, nothing traded): {usd(split['price_effect'])}"
        + (f"  [{token} {row.get('mark_start', 0):.8g} -> {row.get('mark_end', 0):.8g} on "
           f"{row.get('held_end', 0):,.1f} held: {usd(row.get('price_effect', 0.0))}]" if row else ""),
        f"    from trading (holdings changed, at the start's prices): {usd(split['trading_effect'])}",
        f"      booked by the cycles (the arbitrage): {usd(split['booked_by_cycles'])}; outside the cycles: "
        f"{usd(split['outside_cycles'])}",
    ]


# -- arming ------------------------------------------------------------------------------


def arming_gate(
    *,
    wanted: bool,
    wallet_can_sign: bool,
    simulated_funds: bool,
    kucoin_key: bool,
    preflight_problems: list[str],
    force_direction: str,
    private_send_route: bool,
    blockers: list[str],
    halted: str,
    open_positions: int,
    unreadable_audit_lines: int,
    loss_today_usd: float,
    max_daily_loss_usd: float,
    confirmed: bool,
) -> tuple[bool, list[str]]:
    """Whether this session's traders are built armed, and why not.

    The one place arming is decided (``tests/test_live_scripts.py`` holds
    ``live_run`` to it).  Armed only when asked for (``--arm``) and every
    condition holds: a key that can sign for the wallet's own funds, a KuCoin
    key whose preflight found nothing at all, no rehearsal, a private send
    route, a clean audit log (every line readable, nothing open), no position
    open on the rails' books, today's loss under the limit, no halt, and the
    session confirmed by a person at the terminal.  Asked for and refused,
    the caller stops; it does not fall back to a dry run the operator did not
    ask for.  Each of these used to be found only after the setup had
    already bought inventory and sent approvals (review, 2026-09-29).
    """
    if not wanted:
        return False, []
    problems: list[str] = []
    if not wallet_can_sign or simulated_funds:
        problems.append("no wallet key that can sign (ARBSIM_EVM_PRIVATE_KEY)")
    if not kucoin_key:
        problems.append("no KuCoin key (KUCOIN_API_KEY, KUCOIN_API_SECRET, KUCOIN_API_PASSPHRASE)")
    problems.extend(f"KuCoin preflight: {problem}" for problem in preflight_problems)
    if force_direction:
        problems.append("--rehearse-direction carries refused cycles through, which only a dry run may do")
    if not private_send_route:
        problems.append("the chain has no private send route")
    problems.extend(f"the audit log shows something open: {blocker}" for blocker in blockers)
    if unreadable_audit_lines:
        problems.append(f"{unreadable_audit_lines} line(s) of the audit log cannot be read, so what is open "
                        "cannot be known: look at them before trading")
    if open_positions > 0:
        problems.append(f"the rails' books show {open_positions} position(s) open; resolve them with live_status first")
    if loss_today_usd >= max_daily_loss_usd:
        problems.append(f"today's realised loss ${loss_today_usd:,.2f} already reaches the "
                        f"${max_daily_loss_usd:,.2f} limit")
    if halted:
        problems.append(f"the rails are halted: {halted}")
    if not confirmed:
        problems.append("the session was not confirmed at the terminal")
    return not problems, problems


# -- the loop ----------------------------------------------------------------------------


@dataclass
class Summary:
    started_at: float = field(default_factory=time.time)
    cycles: int = 0
    """Cycles whose swap was built: sent when armed, rehearsed when not."""
    sent: int = 0
    complete: int = 0
    exposed: int = 0
    refused: int = 0
    skipped_unfunded: int = 0
    near_misses: int = 0
    """Looks in which the engine's condition pointed a way and the priced
    cycle was refused (minimum profit, a book that cannot take the hedge)."""
    pnl_usd: float = 0.0
    fee_correction_usd: float = 0.0
    """The fees as booked less the fees as paid: KuCoin reports the hedge's
    fee in USDT and takes it, discounted, in KCS.  ``pnl_usd`` plus this is
    the P&L with every fee at what it cost."""
    stopped: str = ""
    portfolio: dict = field(default_factory=dict)
    """``decompose``'s split of the session: the token's price against the
    trading, valued at both ends (empty when either end could not be read)."""

    def line(self) -> str:
        return (f"{self.cycles} cycles ({self.sent} sent, {self.complete} complete, {self.exposed} exposed), "
                f"{self.refused} refused before sending, {self.near_misses} near misses, "
                f"{self.skipped_unfunded} signals not funded, realised P&L ${self.pnl_usd:,.4f} as booked"
                + (f", ${self.pnl_usd + self.fee_correction_usd:,.4f} with the fees as paid"
                   if self.fee_correction_usd else ""))


class LiveLoop:
    """Watches the route and runs a cycle whenever the decision says so.

    ``venues`` does every read and every preview (``scripts/live_run.py``'s
    ``Venues``, or a fake in the tests):

    * ``book()`` -> ``(book, age_s, source)`` or ``None``;
    * ``await rest_book()`` -> ``(book, 0.0, "REST")`` or ``None``: a snapshot read now;
    * ``await pool()`` -> the pool's reading or ``None``;
    * ``await quote(direction, amount_in_raw)`` -> the quoter's output or ``None``;
    * ``await balances()`` -> ``{"wallet USDT": Decimal, "kucoin WOD": ..., ...}``;
    * ``prices()`` -> dollars per unit of the gas coin and fee currencies;
    * ``await gas_price()`` -> wei;
    * ``tape()`` -> an object with ``start()``, ``await stop()``, ``books``, ``pools``;
    * ``await neighbours(block, tx_hash)`` -> journals the pool's swaps around ours;
    * ``await hedge_preview(opp)`` -> the hedge as it would be sent, for a dry run;
    * ``await market_problem()`` -> why the market can no longer be traded (its
      rules read again: closed to trading), or ``""``.
    """

    def __init__(self, *, setup: RouteSetup, settings: Settings, config: object, venues: object,
                 cycle_runner: object, rails: object, armed: bool, wallet_address: str, live_dir: Path,
                 clock: Callable[[], float] = time.time, sleep: Callable = asyncio.sleep,
                 out: Callable[[str], None] = print) -> None:
        if settings.force_direction and armed:
            raise UnsafePlan("a forced direction is a rehearsal; it never runs armed")
        self.setup, self.settings, self.config, self.venues = setup, settings, config, venues
        self.cycle_runner, self.rails, self.armed = cycle_runner, rails, armed
        self.wallet_address, self.live_dir = wallet_address, Path(live_dir)
        self.clock, self.sleep, self.out = clock, sleep, out
        self.summary = Summary(started_at=clock())
        self.stop_requested = False
        self.in_flight = False
        """True from the moment a cycle starts until ``CycleRunner`` returns:
        the stretch in which stopping at once could leave a swap unhedged."""
        self.balances: dict[str, Decimal] = {}
        self._refusals_in_a_row = 0
        self._errors_in_a_row = 0
        self._cycle_failed = False
        self._market_problem = ""
        self._last_heartbeat = 0.0
        self._last_refresh = 0.0
        self._last_unfunded: dict[str, float] = {}
        self._last_near_miss: dict[str, float] = {}
        self._last_near_miss_shown: dict[str, float] = {}
        self._gas_price = 0

    # -- stops -------------------------------------------------------------------------

    def stop_reason(self) -> str:
        if self.stop_requested:
            return "stopped by the operator (Ctrl+C)"
        halted, why = self.rails.is_halted()
        if halted:
            return f"halted: {why}"
        if self.summary.cycles >= self.settings.max_cycles:
            return f"{self.summary.cycles} cycles done (--max-cycles {self.settings.max_cycles})"
        if self.clock() >= self.settings.until:
            return "the session's time is up (--hours)"
        if self._refusals_in_a_row >= MAX_REFUSALS_IN_A_ROW:
            return f"{self._refusals_in_a_row} cycles in a row were refused before sending"
        if self._errors_in_a_row >= MAX_READ_ERRORS_IN_A_ROW:
            return f"{self._errors_in_a_row} market reads in a row failed"
        if self._market_problem:
            return f"the market cannot be traded: {self._market_problem}"
        return ""

    async def snapshot(self, label: str, balances: dict[str, Decimal] | None = None) -> PortfolioSnapshot | None:
        """Both venues' holdings, valued now; journalled as ``portfolio``.  None
        when the balances or every price of the token cannot be read."""
        try:
            held = balances if balances is not None else await self.venues.balances()
            got = self.venues.book() or await self.venues.rest_book()
            reading = await self.venues.pool()
        except Exception as exc:  # noqa: BLE001 - a missing valuation is reported, never fatal
            journal.event("portfolio", label=label, error=f"{type(exc).__name__}: {exc}")
            return None
        snap = portfolio(self.setup, held, got[0] if got else None,
                         getattr(reading, "price_native", None) if reading is not None else None,
                         self.venues.prices(), self.clock())
        journal.event("portfolio", label=label, **snap.as_dict())
        return snap

    async def run(self) -> Summary:
        self.balances = await self.venues.balances()
        self._last_refresh = self.clock()
        self._gas_price = await self.venues.gas_price()
        journal.event("loop_start", armed=self.armed, balances=self.balances, settings=asdict(self.settings))
        start = await self.snapshot("start", self.balances)
        try:
            await self._watch()
        finally:
            end = await self.snapshot("end")
            if start is not None and end is not None:
                self.summary.portfolio = decompose(start, end, self.summary.pnl_usd)
                journal.event("session_pnl", **{k: v for k, v in self.summary.portfolio.items()
                                                 if k not in ("start", "end")})
        journal.event("loop_end", **asdict(self.summary))
        return self.summary

    async def _watch(self) -> None:
        while True:
            reason = self.stop_reason()
            if reason:
                self.summary.stopped = reason
                break
            try:
                await self.step()
                self._errors_in_a_row = 0
            except UnsafePlan as exc:
                # a refusal of our own making, before anything was sent
                self._refusals_in_a_row += 1
                self.summary.refused += 1
                journal.event("step_refused", error=str(exc))
                self.out(f"  refused before sending: {exc}")
                await self.pause(self.settings.cooldown_s)
            except Exception as exc:  # noqa: BLE001 - see below
                if self._cycle_failed:
                    # Past the market reads: whatever a cycle left behind is
                    # not known here, so nothing more is sent until a person
                    # has looked (the cycle's own guard has already recorded
                    # any exposure it could see).
                    self._cycle_failed = False
                    self.rails.halt(f"unexpected error during a cycle: {type(exc).__name__}: {exc}")
                    journal.event("cycle_error", error=f"{type(exc).__name__}: {exc}")
                    self.out(f"  ERROR during a cycle, halted: {type(exc).__name__}: {exc}")
                    continue
                # a market read that failed: look again in a moment
                self._errors_in_a_row += 1
                journal.event("read_error", error=f"{type(exc).__name__}: {exc}")
                if self._errors_in_a_row in (1, 10) or self._errors_in_a_row % 60 == 0:
                    self.out(f"  {time.strftime('%H:%M:%S')}  read failed ({self._errors_in_a_row} in a row): "
                             f"{type(exc).__name__}: {exc}")
                await self.pause(self.settings.interval_s)

    async def pause(self, seconds: float) -> None:
        """Wait, in short steps, and stop waiting as soon as a stop is asked for."""
        end = self.clock() + max(0.0, seconds)
        while not self.stop_requested:
            left = end - self.clock()
            if left <= 0:
                return
            await self.sleep(min(0.5, left))

    # -- one look at the market ----------------------------------------------------------

    async def step(self) -> None:
        now = self.clock()
        if now - self._last_refresh >= self.settings.refresh_s:
            self.balances = await self.venues.balances()
            self._gas_price = await self.venues.gas_price()
            self._market_problem = await self.venues.market_problem()
            self._last_refresh = now
            got = self.venues.book()
            mark = portfolio(self.setup, self.balances, got[0] if got else None, None, self.venues.prices(), now)
            journal.event("balances", balances=self.balances, gas_price_wei=self._gas_price,
                          holdings={a: str(q) for a, q in mark.holdings.items()}, marks=mark.marks,
                          value_usd=round(mark.value, 6))
            if self._market_problem:
                return
        got = self.venues.book()
        reading = await self.venues.pool() if got is not None else None
        if got is None or reading is None:
            if now - self._last_heartbeat >= self.settings.heartbeat_s:
                self._last_heartbeat = now
                self.out(f"  {time.strftime('%H:%M:%S')}  waiting: {'no book' if got is None else 'no pool reading'}")
                journal.event("watch", waiting="no book" if got is None else "no pool reading")
            await self.pause(self.settings.interval_s)
            return
        book, age, source = got
        condition, opp = await price_opportunity(
            self.setup, self.config, self.settings, book, reading, self.venues.quote, now=now,
            book_age=age, book_source=source, force_direction=self.settings.force_direction,
        )
        self._heartbeat(now, book, reading, condition)
        if opp is not None and opp.decision.trade and not opp.forced and age > self.settings.max_book_age_s:
            # The stream's book has not changed for a while: a quiet market,
            # or a stream that stopped updating. Decide again on a snapshot.
            fresh = await self.venues.rest_book()
            reading = await self.venues.pool()
            journal.event("stale_book", age_s=round(age, 3), refreshed=fresh is not None and reading is not None)
            if fresh is None or reading is None:
                await self.pause(self.settings.interval_s)
                return
            book, age, source = fresh
            condition, opp = await price_opportunity(
                self.setup, self.config, self.settings, book, reading, self.venues.quote, now=self.clock(),
                book_age=age, book_source=source,
            )
        if opp is not None and not opp.decision.trade:
            self._near_miss(now, opp, book)
        if opp is None or not opp.decision.trade:
            await self.pause(self.settings.interval_s)
            return
        gas_needed = units_from_raw(gas_budget_wei(self._gas_price, False), 18)
        problem = funding_problem(self.setup, opp, self.balances, gas_needed,
                                  check_cex=self.settings.check_cex_funds)
        if problem:
            self.summary.skipped_unfunded += 1
            if now - self._last_unfunded.get(opp.direction, 0.0) >= 60.0:
                self._last_unfunded[opp.direction] = now
                self.out(f"  {time.strftime('%H:%M:%S')}  TRADE signal {opp.direction} skipped, not funded: {problem}")
                journal.event("unfunded", direction=opp.direction, problem=problem,
                              executable=opp.priced.as_dict(), balances=self.balances)
            await self.pause(self.settings.interval_s)
            return
        try:
            await self.cycle(opp)
        except UnsafePlan:
            raise  # a refusal before anything was sent: counted as one, no halt
        except Exception:
            self._cycle_failed = True
            raise
        await self.pause(self.settings.cooldown_s)

    def needs_bps(self, condition: TakerCondition) -> float:
        """The gap a cycle needs: the engine's condition (break-even plus its
        margin), or break-even plus the minimum profit at this notional,
        whichever is wider.  The heartbeat showed only the first while the
        $0.10 minimum made a $10 cycle need about 137 bps (live session,
        2026-09-30)."""
        floor = condition.breakeven_bps + 1e4 * self.settings.min_profit_usd / max(self.settings.notional, 1e-9)
        return max(condition.spread_bps, floor)

    def _heartbeat(self, now: float, book: object, reading: object, condition: TakerCondition) -> None:
        if now - self._last_heartbeat < self.settings.heartbeat_s:
            return
        self._last_heartbeat = now
        needs = self.needs_bps(condition)
        self.out(f"  {time.strftime('%H:%M:%S')}  bid {book.best_bid:.8g} ask {book.best_ask:.8g}  pool "
                 f"{condition.reference:.8g}  gap {condition.edge_bps:+.1f} bps (needs {needs:.1f})"
                 f"  cycles {self.summary.cycles}/{self.settings.max_cycles}  P&L ${self.summary.pnl_usd:,.4f}")
        journal.event("watch", best_bid=book.best_bid, best_ask=book.best_ask, pool=condition.reference,
                      edge_bps=round(condition.edge_bps, 2), needs_bps=round(needs, 2),
                      condition_bps=round(condition.spread_bps, 2), direction=condition.direction,
                      block=getattr(reading, "block", None))

    def _near_miss(self, now: float, opp: Opportunity, book: object) -> None:
        """The condition pointed a way and the priced cycle was refused: why,
        with the book it was priced on, at most once every 5 s a direction in
        the journal and once a minute on the screen."""
        self.summary.near_misses += 1
        if now - self._last_near_miss.get(opp.direction, 0.0) >= 5.0:
            self._last_near_miss[opp.direction] = now
            journal.event("near_miss", direction=opp.direction, reason=opp.decision.reason,
                          edge_bps=round(opp.condition.edge_bps, 2), executable=opp.priced.as_dict(),
                          bids=book_fields(book, 10).get("bids"), asks=book_fields(book, 10).get("asks"),
                          pool=opp.condition.reference, book_age_s=round(opp.book_age, 3),
                          book_source=opp.book_source)
        if now - self._last_near_miss_shown.get(opp.direction, 0.0) >= 60.0:
            self._last_near_miss_shown[opp.direction] = now
            at_quote = self.gap_at_quote(opp)
            self.out(f"  {time.strftime('%H:%M:%S')}  gap {opp.condition.edge_bps:+.1f} bps at the pool's shown price"
                     + (f", {at_quote:+.1f} bps at its quote for ${self.settings.notional:,.2f}"
                        if at_quote is not None else "")
                     + f" ({opp.direction}): not traded, {opp.decision.reason}")

    @staticmethod
    def gap_at_quote(opp: Opportunity) -> float | None:
        """The gap at the pool's own quote for the cycle's amount, against the
        side of the book the hedge takes: what a cycle could actually use.
        The heartbeat's gap is the pool's shown price, which a large trade, or
        a dip other bots have already bought back, leaves behind (2026-10-01)."""
        priced = opp.priced
        try:
            pool_price = float(priced.dex_quote / priced.dex_base)
        except (ArithmeticError, TypeError, ValueError):
            return None
        if not pool_price > 0 or not opp.cex_price > 0:
            return None
        if opp.direction == Direction.BUY_DEX_SELL_CEX:
            return (opp.cex_price / pool_price - 1.0) * 1e4
        return (pool_price / opp.cex_price - 1.0) * 1e4

    # -- one cycle ------------------------------------------------------------------------

    def slippage_bps(self, opp: Opportunity) -> int:
        """How far below its quote the swap may fill: the decided profit above
        the minimum, in bps of the notional, and never more than
        ``--slippage-bps``.  A pool that moves further between the decision
        and the block would take the cycle under the minimum, so the swap is
        refused at its simulation (free) or reverts (the gas) instead.  On
        the first live dry run the pool moved 22.3 bps against a decided
        $0.035 cycle within 0.37 s, and a flat 50 bps minimum would have sent
        it anyway (2026-10-01)."""
        if opp.forced:
            return self.settings.slippage_bps
        room = ((opp.priced.pnl_usd or 0.0) - self.settings.min_profit_usd) / max(self.settings.notional, 1e-9)
        return max(1, min(self.settings.slippage_bps, int(room * 1e4)))

    def plan(self, opp: Opportunity) -> SwapPlan:
        s = self.setup
        token_in, token_out, _, _, _, _ = s.sides(opp.direction)
        return SwapPlan(
            chain=s.chain, dex=s.dex, kind=s.kind, token_in=token_in, token_out=token_out,
            amount_in_raw=opp.amount_in_raw, min_out_raw=min_out_raw(opp.quoted_out_raw, self.slippage_bps(opp)),
            quoted_out_raw=opp.quoted_out_raw, recipient=self.wallet_address, fee_bps=s.fee_bps, stable=s.stable,
            pool_factory=s.pool_factory or s.factory, quote_token=s.quote, quote_usd=1.0,
        )

    async def cycle(self, opp: Opportunity) -> object:
        s = self.setup
        tokens = {s.base.lower(): {"symbol": s.base_symbol, "decimals": s.base_decimals},
                  s.quote.lower(): {"symbol": s.quote_symbol, "decimals": s.quote_decimals}}
        journal.event("decision", trade=True, direction=opp.direction, reason=opp.decision.reason,
                      forced=opp.forced, executables={opp.direction: opp.priced.as_dict()}, tokens=tokens,
                      amount_in_raw=opp.amount_in_raw, quoted_out_raw=opp.quoted_out_raw,
                      slippage_bps=self.slippage_bps(opp), condition=asdict(opp.condition))
        journal.event("market", phase="send", book_source=opp.book_source, book_age_s=round(opp.book_age, 3),
                      **book_fields(opp.book), pool_price_native=opp.reading.price_native,
                      pool_reserve_base=opp.reading.reserve_base, pool_reserve_quote=opp.reading.reserve_quote,
                      pool_observed_at=opp.reading.observed_at, quoted_out_raw=opp.quoted_out_raw,
                      amount_in_raw=opp.amount_in_raw, executable=opp.priced.as_dict(),
                      decision=asdict(opp.decision), hedge_limit=opp.limit, seconds_after_decision=0.0)
        plan = self.plan(opp)
        before = dict(self.balances)
        started = self.rails.record("cycle_start", {
            "chain": s.chain, "symbol": s.symbol, "direction": opp.direction, "base_token": s.base,
            "quote_token": s.quote, "amount_in_raw": str(opp.amount_in_raw),
            "quoted_out_raw": str(plan.quoted_out_raw), "deadline": plan.deadline,
            "hedge_side": "sell" if opp.direction == Direction.BUY_DEX_SELL_CEX else "buy",
            "hedge_size": str(opp.priced.size), "hedge_limit": str(opp.limit),
            "balances_before": {k: str(v) for k, v in before.items()}, "runner": "live_run",
        })
        if started is False:
            self.out("  the audit log could not record the cycle's start; nothing was run")
            self.rails.halt("the audit log could not record a cycle's start")
            return None
        decided = "n/a" if opp.priced.pnl_usd is None else f"${opp.priced.pnl_usd:,.4f}"
        self.out(f"\n  {time.strftime('%H:%M:%S')}  CYCLE {self.summary.cycles + 1}: {opp.direction}, "
                 f"decided P&L {decided} ({opp.decision.reason})"
                 + (f" [{opp.priced.problem}]" if opp.priced.problem else ""))
        tape = self.venues.tape()
        tape.start()
        try:
            self.in_flight = True
            try:
                outcome = await self.cycle_runner.run(
                    plan, s.symbol, opp.direction, cex_price=opp.cex_price, prices_usd=self.venues.prices(),
                    notional_usd=self.settings.notional,
                )
            finally:
                self.in_flight = False
            journal.event("cycle_outcome", **outcome.as_dict())
            dex = outcome.dex
            note_block = getattr(self.venues, "note_block", None)
            if note_block is not None and dex is not None and dex.mined and dex.block_number:
                note_block(dex.block_number)  # no balance is read older than our swap
            if dex is not None and dex.sent and self.settings.observe_s > 0:
                await self.pause(self.settings.observe_s)
            if dex is not None and dex.mined and dex.block_number:
                await self.venues.neighbours(dex.block_number, dex.tx_hash)
        finally:
            await tape.stop()
            journal.event("tape_done", books=tape.books, pools=tape.pools)
        return await self._after(opp, outcome, before)

    async def _after(self, opp: Opportunity, outcome: object, before: dict[str, Decimal]) -> object:
        dex = outcome.dex
        sent = bool(dex is not None and dex.sent)
        if dex is None:
            self._refusals_in_a_row += 1
            self.summary.refused += 1
            self.out(f"  refused before sending: {outcome.reason}")
            self._record(opp, outcome, before, before, [], "")
            return outcome
        if not sent and self.armed:
            # Built and not broadcast (a simulation under the minimum, say):
            # a refusal, not a cycle -- it must not use up --max-cycles or
            # reset the refusal count. No hedge preview: on an armed trader
            # a "preview" would be a real order hedging nothing. An approval
            # may have been mined on the way, so the balances are read again.
            self._refusals_in_a_row += 1
            self.summary.refused += 1
            self.out(f"  the swap was not sent: {outcome.reason}")
            try:
                self.balances = await self.venues.balances()
                self._last_refresh = self.clock()
            except Exception as exc:  # noqa: BLE001 - read again at the next refresh
                journal.event("read_error", error=f"{type(exc).__name__}: {exc}")
            self._record(opp, outcome, before, self.balances, [], "")
            return outcome
        self._refusals_in_a_row = 0
        self.summary.cycles += 1
        if not sent:
            # a dry run: the swap was built and signed, and the hedge is shown
            preview = await self.venues.hedge_preview(opp)
            self.out(f"  rehearsed, NOT sent ({outcome.reason}); the hedge would have been "
                     f"{preview.get('body') or preview}")
            self._record(opp, outcome, before, before, [], "", preview=preview)
            return outcome
        self.summary.sent += 1
        if outcome.complete:
            self.summary.complete += 1
        if outcome.exposed:
            self.summary.exposed += 1
        if outcome.pnl_usd is not None:
            self.summary.pnl_usd += outcome.pnl_usd
        try:
            after = await self.venues.balances()
        except Exception as exc:  # noqa: BLE001 - an unreconciled cycle stops the session
            self.rails.halt(f"balances unreadable after a sent cycle ({type(exc).__name__}: {exc}); "
                            "reconcile both venues by hand with live_status")
            self.out(f"  balances unreadable after the cycle, halted: {exc}")
            self._record(opp, outcome, before, {}, [f"balances unreadable: {exc}"], "")
            return outcome
        self.balances = after
        self._last_refresh = self.clock()
        differences, matched = reconcile(
            self.setup, before, after, outcome, opp, prices=self.venues.prices(), gas_price_wei=self._gas_price,
            kcs_discount=self.settings.kcs_discount,
        )
        journal.event("reconcile", before=before, after=after, differences=differences, matched=matched,
                      pnl_usd=outcome.pnl_usd, complete=outcome.complete, exposed=outcome.exposed,
                      exposure_note=outcome.exposure_note)
        if differences:
            self.rails.halt("reconciliation after the cycle: " + "; ".join(differences))
        elif matched == KCS_FEE_READING:
            self._fee_as_paid(before, after, outcome)
        self.out(f"  realised ${outcome.pnl_usd if outcome.pnl_usd is not None else 0.0:,.4f}"
                 f"{' (complete)' if outcome.complete else ''}{' EXPOSED: ' + outcome.exposure_note if outcome.exposed else ''}"
                 f"; reconcile: {'; '.join(differences) if differences else 'both venues agree'}"
                 f"; session P&L ${self.summary.pnl_usd:,.4f}")
        self._record(opp, outcome, before, after, differences, matched)
        return outcome

    def _fee_as_paid(self, before: dict[str, Decimal], after: dict[str, Decimal], outcome: object) -> None:
        """KuCoin took the hedge's fee in KCS: what it cost, against what the
        cycle booked (the fill's own fee, in USDT)."""
        fill = getattr(outcome, "fill", None) or {}
        kcs_usd = self.venues.prices().get("KCS") or 0.0
        spent = before.get("kucoin KCS", Decimal(0)) - after.get("kucoin KCS", Decimal(0))
        currency = str(fill.get("feeCurrency") or self.setup.quote_symbol).upper()
        if spent <= 0 or not kcs_usd > 0 or currency != self.setup.quote_symbol.upper():
            return
        booked = float(fill.get("fee") or 0.0)
        paid = float(spent) * kcs_usd
        self.summary.fee_correction_usd += booked - paid
        journal.event("fee_as_paid", kcs_spent=spent, kcs_usd=kcs_usd, paid_usd=round(paid, 6),
                      booked_usd=round(booked, 6), correction_usd=round(booked - paid, 6),
                      share_of_booked=round(paid / booked, 4) if booked else None)
        self.out(f"  the fee was paid in KCS: {format_decimal(spent)} KCS (${paid:,.4f}), not the "
                 f"{booked:,.4f} {currency} reported; with it, this cycle made "
                 f"${(outcome.pnl_usd or 0.0) + booked - paid:,.4f}")

    def _record(self, opp: Opportunity, outcome: object, before: dict, after: dict, differences: list[str],
                matched: str, preview: dict | None = None) -> None:
        append_record(self.live_dir / LOG_NAME, {
            "t": round(self.clock(), 3), "event": "cycle", "armed": self.armed, "symbol": self.setup.symbol,
            "direction": opp.direction, "forced": opp.forced, "decided": opp.priced.as_dict(),
            "decision": asdict(opp.decision), "outcome": outcome.as_dict(), "pnl_usd": outcome.pnl_usd,
            "balances_before": {k: str(v) for k, v in before.items()},
            "balances_after": {k: str(v) for k, v in after.items()},
            "reconcile": differences, "reconciled_as": matched, "hedge_preview": preview or {},
        })
