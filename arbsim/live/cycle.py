"""Run both legs of an arbitrage, and survive the half that fails.

The simulator settles a cycle atomically: both legs execute, or neither is
attempted.  Nothing on a real venue works that way.  A DEX swap takes
seconds and can revert; a CEX order fills in milliseconds and cannot be
recalled.  Between them lies the only genuinely new risk in going live --
**leg risk**, where one side of the trade happens and the other does not,
leaving inventory nobody asked for and an unhedged position.

Four decisions shape everything here.

*The slow, uncertain leg goes first.*  The swap is the leg that can revert,
that takes seconds, and whose failure is free.  Running it first means a
revert costs gas and nothing else: no position is opened and there is
nothing to unwind.  Running the CEX first would mean every DEX revert left
an unwanted position, converting a free failure into an expensive one.
Everything that could stop the hedge -- the exchange's minimums, a closed
market, the rails' caps, costs that cannot be priced -- is checked before
the swap, while refusing is still free.

*The hedge is bounded, and it is one order.*  It is an immediate-or-cancel
limit at the decided price plus a bounded margin, never a market order: the
books this project trades are thin enough for a $50 market order to walk
several levels.  It carries one clientOid for its whole life.  It is sent
again only after a rate-limit refusal, which creates nothing.  After any
send whose answer is lost it is looked up -- active or settled -- and never
sent again: a lookup that cannot find it leaves its fate unknown, and that
halts.  KuCoin's old clientOid lookup said "order not exist" for a settled
order too, so a resend on that answer was a second real order; the current
one finds settled orders, but placement is asynchronous and its answer can
lag, so not finding the hedge still proves nothing.

*A half-done cycle halts the bot.*  When the swap succeeds and the CEX leg
does not -- refused, unknown, or filled only in part -- we are holding
inventory.  The tempting response, unwinding automatically, is how a bad
minute becomes a bad day: the unwind is itself an order into whatever just
moved against us.  The position is recorded precisely and the bot stops
for a human.

*A finished cycle is booked at what the venues report.*  The rails' daily
loss limit reads realised P&L, and the only way a position slot is freed is
``note_settled`` with that P&L: the quote spent on chain or received as the
wallet measured it, the funds and fee the exchange reports for the fill,
the gas, and any residue under dust, each priced in dollars from prices the
caller supplies fresh for the cycle.  The hedge is sized on what the swap
measurably delivered, not on its simulation.

Nothing here decides *whether* to trade.  It carries out a cycle the rails
have approved, and reports exactly what happened -- including, above all,
when it does not know.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal

from ..exchanges.evm_rpc import RpcError
from .evm_trade import EvmTrader, SwapPlan, SwapResult, UnsafePlan
from . import journal
from .kucoin_trade import (
    FOUND,
    UNKNOWN,
    USD_QUOTES,
    Fill,
    OrderLookup,
    OrderRejected,
    format_decimal,
    new_client_oid,
    to_decimal,
)
from .safety import HEDGE, LimitBreached, TradingHalted

logger = logging.getLogger(__name__)

CEX_RETRIES = 2
"""Resends after a rate-limit refusal, the only answer that proves no order
was created.  Bounded: retrying forever turns one stuck leg into an
unbounded loop.  A resend carries the same clientOid."""

CEX_RETRY_DELAY = 1.0

CEX_LOOKUPS = 3
"""How many times a lost order is looked up before its fate is unknown."""

CEX_LOOKUP_DELAY = 1.0
"""Seconds between lookups: long enough for a settled order to reach the
done list, short enough that an unhedged position is not left waiting."""

FILL_CHECKS = 5
FILL_CHECK_DELAY = 0.5
"""An IOC order is done at once; its status can lag by a moment."""

DEFAULT_CEX_MARGIN_BPS = 25.0
"""How far past the decided price the hedge may fill, by default.

The limit is the decided bid less this for a sell, the decided ask plus
this for a buy.  Tighter fills less often; looser gives back edge that on
the measured routes is tens of basis points in total."""

MAX_CEX_MARGIN_BPS = 100.0
"""The same ceiling the DEX leg's slippage has: past it a limit is a market
order with extra steps."""

ORDERS_BEFORE_HEDGE = 2
"""Transactions a cycle may send before its hedge: the swap, and the
approval it can need.  The hedge is judged against the day's order cap as
if both had gone, so a cap the swap would fill refuses the cycle while
refusing is free, not the hedge after the swap has settled."""

HEDGE_HEADROOM = Decimal("0.01")
"""What a hedge may sell above the swap's quoted delivery.

A swap can deliver more than its quote when the pool moves our way before
the block, and the hedge sells what arrived.  The rails are asked about the
hedge at the quote plus this before the swap, the exchange balance is
checked with the same margin (``once.cex_needs``), and the hedge is never
larger than what was checked: anything delivered above it is left as a
residual, recorded like any other, rather than sent to be refused by the
cap after the swap has settled."""

DEFAULT_DUST_USD = 0.50
"""What an unhedged remainder may be worth before it is a position.

Rounding the hedge down to the exchange's increment always leaves a
little -- up to one POP, about five cents -- and halting on that would halt
every cycle.  A remainder worth more than this is a partial fill, and a
partial fill is an open position."""

NATIVE_SYMBOL: dict[str, str] = {
    "ethereum": "ETH",
    "base": "ETH",
    "arbitrum": "ETH",
    "optimism": "ETH",
    "bsc": "BNB",
    "polygon": "POL",
    "avalanche": "AVAX",
}
"""The currency each chain charges gas in, for pricing a cycle's gas."""


class Direction:
    """Which venue is bought and which is sold."""

    BUY_DEX_SELL_CEX = "buy_dex_sell_cex"
    BUY_CEX_SELL_DEX = "buy_cex_sell_dex"


def _to_units(raw: int, decimals: int) -> Decimal:
    """Raw integer amount to whole tokens, exactly: a shift, not a division."""
    return Decimal(raw).scaleb(-decimals)


def _symbol_parts(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.upper().partition("-")
    if not base or not quote:
        raise UnsafePlan(f"not a KuCoin symbol: {symbol!r}")
    return base, quote


def _matched_size(placed: object | None) -> Decimal | None:
    """What the placement's own answer said matched, once matching was done.

    KuCoin's synchronous order answer states ``status`` and ``dealSize``;
    only a "done" order's size is final.  ``None`` when there is no such
    answer (the hedge was found by a lookup) or it did not say.
    """
    if placed is None or str(getattr(placed, "status", "") or "").lower() != "done":
        return None
    size = getattr(placed, "deal_size", None)
    return size if isinstance(size, Decimal) else None


matched_size = _matched_size
"""The same rule for any other IOC order the scripts place (the inventory buy)."""


@dataclass
class CycleOutcome:
    """What happened, in enough detail to act on a partial failure.

    ``exposed`` is the field that matters.  Every other field describes a
    trade; this one says whether we are holding something we did not
    intend to hold, which is the state a human has to resolve.
    """

    direction: str = ""
    chain: str = ""
    cex_symbol: str = ""
    base_token: str = ""
    """The traded token's contract; with the chain and the symbol, what an
    unwind needs to name both venues without reading the note's prose."""
    quote_token: str = ""
    dex: SwapResult | None = None
    cex_order_id: str = ""
    cex_client_oid: str = ""
    cex_filled: bool = False
    hedge_size: Decimal = Decimal(0)
    """Base units the hedge set out to trade: what the swap moved."""
    hedge_limit: Decimal = Decimal(0)
    fill: dict = field(default_factory=dict)
    residual_base: Decimal = Decimal(0)
    """Base units the hedge left unmatched: held after a sell hedge, owed
    after a buy hedge."""
    residual_usd: float = 0.0
    delivered_raw: int | None = None
    """What the swap measurably put in the wallet, raw; ``None`` if unmeasured."""
    delivery_flag: str = ""
    """Why the delivery cannot be trusted as the model assumed, if it cannot."""
    pnl_usd: float | None = None
    complete: bool = False
    exposed: bool = False
    hedge_unknown: bool = False
    """The hedge may or may not exist: it must be looked up by its clientOid
    before anything else is sent, never re-placed on a guess."""
    exposure_note: str = ""
    reason: str = ""
    started_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        return {
            "direction": self.direction,
            "chain": self.chain,
            "cex_symbol": self.cex_symbol,
            "base_token": self.base_token,
            "quote_token": self.quote_token,
            "dex_tx": self.dex.tx_hash if self.dex else "",
            "dex_nonce": self.dex.nonce if self.dex else None,
            "dex_fees": dict(self.dex.fees) if self.dex else {},
            "dex_succeeded": bool(self.dex and self.dex.succeeded),
            "dex_unknown": bool(self.dex and self.dex.unknown),
            "dex_simulated_out": str(self.dex.simulated_out_raw) if self.dex else "",
            "dex_delivered_out": (
                str(self.delivered_raw) if self.delivered_raw is not None else None
            ),
            "delivery_source": self.dex.delivery_source if self.dex else "",
            "delivery_flag": self.delivery_flag,
            "cex_order_id": self.cex_order_id,
            "cex_client_oid": self.cex_client_oid,
            "cex_filled": self.cex_filled,
            "hedge_size": str(self.hedge_size),
            "hedge_limit": str(self.hedge_limit),
            "fill": self.fill,
            "residual_base": str(self.residual_base),
            "residual_usd": self.residual_usd,
            "pnl_usd": self.pnl_usd,
            "complete": self.complete,
            "exposed": self.exposed,
            "hedge_unknown": self.hedge_unknown,
            "exposure_note": self.exposure_note,
            "reason": self.reason,
            "started_at": self.started_at,
        }


@dataclass
class CycleRunner:
    """Executes one arbitrage cycle across a DEX and a CEX."""

    trader: EvmTrader
    cex: object
    rails: object | None = None
    cex_margin_bps: float = DEFAULT_CEX_MARGIN_BPS
    dust_usd: float = DEFAULT_DUST_USD

    def __post_init__(self) -> None:
        if not 0.0 <= self.cex_margin_bps <= MAX_CEX_MARGIN_BPS:
            raise UnsafePlan(
                f"CEX limit margin {self.cex_margin_bps} bps is outside "
                f"0-{MAX_CEX_MARGIN_BPS:.0f} bps"
            )
        if self.dust_usd < 0:
            raise UnsafePlan("dust cannot be negative")
        # One set of books. The swap opens a position on its trader's rails
        # and the cycle frees it on its own; were they two objects, the slot
        # would never be freed on the first and the loss limit would read
        # the second, which never saw the orders.
        books = [
            rails
            for rails in (
                self.rails,
                getattr(self.trader, "rails", None),
                getattr(self.cex, "rails", None),
            )
            if rails is not None
        ]
        if any(rails is not books[0] for rails in books):
            raise UnsafePlan(
                "the swap, the hedge and the cycle must keep one set of books: "
                "they were given different safety rails"
            )
        if self.rails is None and books:
            self.rails = books[0]

    def hedge_limit(self, cex_price: float | Decimal, side: str) -> Decimal:
        """The worst price the hedge accepts: the decided price, less the
        margin for a sell and plus it for a buy."""
        price = to_decimal(cex_price)
        if not price > 0:
            raise UnsafePlan(f"non-positive decided price {cex_price}")
        margin = to_decimal(self.cex_margin_bps) / Decimal(10_000)
        return price * (1 - margin) if side == "sell" else price * (1 + margin)

    async def run(
        self,
        plan: SwapPlan,
        cex_symbol: str,
        direction: str,
        *,
        cex_price: float,
        prices_usd: dict[str, float],
        notional_usd: float | None = None,
    ) -> CycleOutcome:
        """Swap first, then hedge on the CEX, then book what it realised.

        ``cex_price`` is the price the decision was made at: the bid a sell
        was decided on, the ask a buy was.  ``prices_usd`` prices, fresh for
        this cycle, the currencies its costs are paid in -- the chain's gas
        token and the exchange's quote currency at least.  ``notional_usd``
        is the caller's own figure, passed through to the trader.
        """
        outcome = CycleOutcome(direction=direction, chain=plan.chain, cex_symbol=cex_symbol)

        if direction not in (Direction.BUY_DEX_SELL_CEX, Direction.BUY_CEX_SELL_DEX):
            raise UnsafePlan(f"unknown direction {direction!r}")
        buys_on_dex = direction == Direction.BUY_DEX_SELL_CEX
        outcome.base_token = plan.base_token
        outcome.quote_token = plan.quote_token
        if plan.buys_base != buys_on_dex:
            raise UnsafePlan(
                f"a {direction} cycle needs a swap that "
                f"{'buys' if buys_on_dex else 'sells'} the traded token"
            )
        cex_side = "sell" if buys_on_dex else "buy"
        cex_base, cex_quote = _symbol_parts(cex_symbol)
        limit = self.hedge_limit(cex_price, cex_side)
        swap_armed = getattr(self.trader, "armed", None)
        hedge_armed = getattr(self.cex, "armed", None)
        if swap_armed is not None and hedge_armed is not None and bool(swap_armed) != bool(hedge_armed):
            # A real swap hedged by a rehearsal is an unhedged position; a
            # rehearsed swap hedged for real is a naked order.
            raise UnsafePlan("the swap and the hedge must be armed together, or neither")
        native = NATIVE_SYMBOL.get(plan.chain.lower())
        missing = [
            name for name in (native, cex_quote)
            if not name or not (prices_usd.get(name) or 0.0) > 0
        ]
        if missing:
            outcome.reason = (
                "cannot price the cycle's costs: no dollar price for "
                + ", ".join(str(name) for name in missing)
            )
            return outcome

        if self.rails is not None:
            halted, reason = self.rails.is_halted()
            if halted:
                outcome.reason = f"halted: {reason}"
                return outcome

        # -- the hedge must be placeable before anything is spent ----------
        # A hedge the exchange will refuse -- below its minimum size, on a
        # market closed to trading -- is found out here for free, rather
        # than after the swap has settled and the position is ours.
        problem, ceiling = await self._hedge_refusal(plan, cex_symbol, limit, buys_on_dex)
        if problem:
            outcome.reason = f"hedge cannot be placed: {problem}"
            return outcome

        journal.event("cycle_begin", direction=direction, cex_symbol=cex_symbol, cex_side=cex_side,
                      cex_price=cex_price, hedge_limit=limit, hedge_ceiling=ceiling, chain=plan.chain,
                      dex=plan.dex, kind=plan.kind, token_in=plan.token_in, token_out=plan.token_out,
                      amount_in_raw=plan.amount_in_raw, quoted_out_raw=plan.quoted_out_raw,
                      min_out_raw=plan.min_out_raw, deadline=plan.deadline, notional_usd=notional_usd)
        # -- leg one: the swap, which may revert for free -------------------
        try:
            outcome.dex = await self.trader.execute(plan, notional_usd)
        except (UnsafePlan, LimitBreached, TradingHalted, RpcError) as exc:
            # execute raises only before anything is sent (once a transaction
            # is out it returns, unknown if it must): a read that failed on
            # the way is a refusal, not a transaction of unknown fate
            outcome.reason = f"swap refused: {exc}"
            journal.event("cycle_swap", refused=str(exc))
            return outcome
        dex = outcome.dex
        journal.event("cycle_swap", sent=dex.sent, succeeded=dex.succeeded, unknown=dex.unknown,
                      mined=dex.mined, tx_hash=dex.tx_hash, block=dex.block_number, gas_used=dex.gas_used,
                      simulated_out_raw=dex.simulated_out_raw, reason=dex.reason)

        if outcome.dex.unknown:
            return self._unknown_swap(outcome, plan)

        gas_usd = (
            float(_to_units(outcome.dex.total_gas_wei, 18)) * prices_usd[native]
        )

        if not outcome.dex.sent:
            # Not armed, or refused before broadcast. Nothing happened, so
            # there is nothing to hedge and nothing to unwind -- except any
            # approval that was mined on the way, whose gas is spent.
            outcome.reason = outcome.dex.reason or "swap not sent"
            if outcome.dex.extra_gas_wei and self.rails is not None:
                self.rails.note_pnl(-gas_usd)
            return outcome

        if not outcome.dex.succeeded:
            # Mined and reverted: the gas is the whole cost, and the slot the
            # swap took is free again.
            outcome.reason = outcome.dex.reason or "swap did not succeed"
            outcome.pnl_usd = -gas_usd
            if self.rails is not None:
                self.rails.note_settled(outcome.pnl_usd)
            return outcome

        # -- leg two: the hedge, which we are now committed to --------------
        # From here a failure leaves a position. The swap has settled, so
        # whatever stops the rest -- an error, a Ctrl-C, a cancelled task --
        # is recorded as exposure and halts before it propagates. That
        # includes measuring what the swap delivered, which is the first
        # thing done here: it can take minutes on a hung endpoint.
        try:
            return await self._hedge_and_book(
                outcome, plan, cex_symbol, cex_side, cex_base, cex_quote, limit,
                buys_on_dex, cex_price, gas_usd, prices_usd, ceiling,
            )
        except BaseException as exc:
            self._interrupted(outcome, plan, cex_symbol, cex_side, cex_base, exc)
            raise

    async def _hedge_and_book(
        self,
        outcome: CycleOutcome,
        plan: SwapPlan,
        cex_symbol: str,
        cex_side: str,
        cex_base: str,
        cex_quote: str,
        limit: Decimal,
        buys_on_dex: bool,
        cex_price: float,
        gas_usd: float,
        prices_usd: dict[str, float],
        ceiling: Decimal | None = None,
    ) -> CycleOutcome:
        """Measure what the settled swap moved, hedge it, then book the
        cycle or record what is held.

        ``ceiling`` is the largest hedge the rails were asked about before
        the swap; a delivery above it is hedged up to it and the rest left
        as a recorded residual, never sent as an order the cap refuses.
        """
        base_decimals = await self.trader.decimals(plan.chain, plan.base_token)
        quote_decimals = await self.trader.decimals(plan.chain, plan.quote_token)
        outcome.hedge_limit = limit
        if not buys_on_dex:
            # Known exactly before anything is read: the swap sold this much,
            # so an interruption from here on records what is owed.
            outcome.hedge_size = _to_units(plan.amount_in_raw, base_decimals)
        await self._measure(plan, outcome.dex)
        delivered_raw = self._delivery(outcome, plan)
        measured = outcome.dex.delivered_out_raw is not None
        journal.event("swap_delivered", tx_hash=outcome.dex.tx_hash, delivered_out_raw=outcome.dex.delivered_out_raw,
                      source=outcome.dex.delivery_source, simulated_out_raw=outcome.dex.simulated_out_raw,
                      quoted_out_raw=plan.quoted_out_raw, min_out_raw=plan.min_out_raw, used_raw=delivered_raw)
        if buys_on_dex:
            if delivered_raw <= 0:
                # Paid and received nothing measurable. Selling tokens that
                # never arrived would open a position, not close one.
                outcome.reason = outcome.delivery_flag
                return self._exposed(outcome, plan, cex_symbol, cex_side, cex_base, False)
            base_moved = _to_units(delivered_raw, base_decimals)
            dex_quote_usd = -float(_to_units(plan.amount_in_raw, quote_decimals)) * plan.quote_usd
        else:
            base_moved = _to_units(plan.amount_in_raw, base_decimals)
            dex_quote_usd = float(_to_units(delivered_raw, quote_decimals)) * plan.quote_usd
        outcome.hedge_size = base_moved
        quote_usd = prices_usd[cex_quote]
        hedge = base_moved
        if ceiling is not None and ceiling > 0 and hedge > ceiling:
            # More arrived than the rails were asked about. Hedging it all
            # would be refused by the per-trade cap and leave everything
            # unhedged; hedging what was cleared leaves a small, recorded
            # residual, which the dust rule below judges like any other.
            logger.warning(
                "the swap delivered %s %s, above the %s the rails cleared; hedging %s",
                base_moved, cex_base, ceiling, ceiling,
            )
            hedge = ceiling

        journal.event("cycle_hedge", cex_symbol=cex_symbol, side=cex_side, size=hedge, limit=limit,
                      decided_price=cex_price, base_moved=base_moved, ceiling=ceiling)
        order_id, unknown, placed = await self._place_hedge(
            outcome, cex_symbol, cex_side, hedge, limit
        )
        journal.event("cycle_hedge_placed", order_id=order_id, unknown=unknown,
                      status=getattr(placed, "status", None), deal_size=getattr(placed, "deal_size", None),
                      cancelled_size=getattr(placed, "cancelled_size", None),
                      client_oid=outcome.cex_client_oid)

        fill: Fill | None = None
        if order_id:
            outcome.cex_order_id = order_id
            try:
                # KuCoin reads an order only with its market. The placement's
                # own answer says what matched; the order's record adds the
                # funds and the fee, and the two must agree.
                fill = await self.cex.confirm_fill(
                    order_id, cex_symbol, checks=FILL_CHECKS, delay=FILL_CHECK_DELAY,
                    matched_size=_matched_size(placed),
                )
            except Exception as exc:  # noqa: BLE001 - placed, fill unknown
                unknown = True
                journal.event("cycle_fill", order_id=order_id, unknown=True, error=str(exc))
                outcome.reason = f"hedge {order_id} was placed but its fill is unknown: {exc}"

        if fill is not None:
            journal.event("cycle_fill", order_id=order_id, size=fill.size, funds=fill.funds, fee=fill.fee,
                          fee_currency=fill.fee_currency, active=fill.active, cancelled=fill.cancelled,
                          hedge_size=hedge, limit=limit, decided_price=cex_price, raw=fill.raw)
            outcome.fill = fill.raw
            outcome.cex_filled = fill.size > 0
            outcome.residual_base = base_moved - fill.size
            outcome.residual_usd = float(abs(outcome.residual_base) * to_decimal(cex_price)) * quote_usd
            if outcome.residual_usd <= self.dust_usd and measured:
                settled = self._settle(
                    outcome, fill, cex_side, cex_base, cex_quote, cex_price,
                    dex_quote_usd, gas_usd, prices_usd,
                )
                if settled.delivery_flag:
                    self._flag_delivery(settled)
                return settled
            if not measured:
                # The hedge matched an estimate. What is left over cannot be
                # known, so the position is not closed on the books.
                outcome.reason = outcome.delivery_flag
            else:
                outcome.reason = (
                    f"the hedge filled {fill.size} of {base_moved} {cex_base}; "
                    f"{outcome.residual_base} (${outcome.residual_usd:,.2f}) is unhedged"
                )
        elif not order_id and not outcome.reason:
            outcome.reason = "the hedge was not placed"

        # -- the state this module exists for -------------------------------
        return self._exposed(outcome, plan, cex_symbol, cex_side, cex_base, unknown)

    # -- the hedge ----------------------------------------------------------

    async def _hedge_refusal(
        self,
        plan: SwapPlan,
        cex_symbol: str,
        limit: Decimal,
        buys_on_dex: bool,
    ) -> tuple[str, Decimal | None]:
        """Why the hedge this swap implies could not be placed, or ``""``;
        and the largest hedge the rails cleared, or ``None`` without rails.

        The exchange's minimums are checked at the least the swap can move:
        its minimum output when it buys on chain, its exact input when it
        sells.  The rails are asked about the most the hedge may need to
        trade -- the quoted output plus ``HEDGE_HEADROOM`` when the swap
        buys (it can deliver above its quote, and the hedge sells what
        arrived), or the exact input when it sells -- valued at its own
        limit, exactly as the trader will value it, and as if the swap and
        its approval had already been sent.  Checked at the bare quote, a
        delivery 0.6% above it was refused by the cap after the swap had
        settled.  A hedge the rails would refuse once the swap has settled
        is an unhedged position; refused here, it is a cycle that never
        started.  Anything that stops the check -- rules that cannot be
        read, decimals the chain will not give -- is itself a refusal,
        since the alternative is finding out after the swap.
        """
        refusal = getattr(self.cex, "key_refusal", "")
        if refusal:
            return f"the exchange preflight refused this key or account: {refusal}", None
        try:
            rules = await self.cex.symbol_rules(cex_symbol)
            base_decimals = await self.trader.decimals(plan.chain, plan.base_token)
            price = rules.round_price(limit, "sell" if buys_on_dex else "buy")
            least = plan.min_out_raw if buys_on_dex else plan.amount_in_raw
            problem = rules.refusal(
                size=rules.round_size(_to_units(least, base_decimals)), price=price
            )
            protection = getattr(rules, "price_limit_rate", None)
            if not problem and protection and to_decimal(self.cex_margin_bps) / 10_000 >= protection:
                # KuCoin cancels a limit order priced past the market's
                # protection threshold: the hedge would fill nothing.
                problem = (
                    f"the hedge's limit is {self.cex_margin_bps:g} bps past the decided price, at or "
                    f"beyond {cex_symbol}'s price protection of {format_decimal(protection * 10_000)} bps: KuCoin "
                    "would cancel it unfilled"
                )
            if problem or self.rails is None:
                return problem, None
            if rules.quote_currency not in USD_QUOTES:
                return f"the rails cannot value a hedge quoted in {rules.quote_currency}", None
            if buys_on_dex:
                most = _to_units(plan.quoted_out_raw, base_decimals) * (1 + HEDGE_HEADROOM)
            else:
                most = _to_units(plan.amount_in_raw, base_decimals)
            size = rules.round_size(most)
            self.rails.check(
                float(size * price),
                kind=HEDGE,
                rehearsal=True,
                after_orders=ORDERS_BEFORE_HEDGE,
            )
            return "", size
        except Exception as exc:  # noqa: BLE001 - nothing is spent yet; refuse
            return f"{type(exc).__name__}: {exc}", None

    async def _place_hedge(
        self,
        outcome: CycleOutcome,
        cex_symbol: str,
        cex_side: str,
        size: Decimal,
        limit: Decimal,
    ) -> tuple[str, bool, object | None]:
        """Place the hedge exactly once; return (order id, unknown, placement).

        ``placement`` is the trader's answer to the order itself (its
        ``status`` and ``dealSize``), or ``None`` when the hedge was found by
        a lookup or not placed.  One clientOid for the hedge's whole life.
        A refusal is final unless it was for rate.  A send with no clear
        answer is looked up, active and settled, and never sent again: not
        finding it proves nothing -- placement is asynchronous, and an
        order can lag both KuCoin's clientOid lookup and its done list --
        so the hedge is left unknown and the cycle halts for a human.
        """
        client_oid = new_client_oid()
        outcome.cex_client_oid = client_oid
        for attempt in range(1 + CEX_RETRIES):
            try:
                # closing: the swap has settled, so a halt must not refuse
                # the one order that closes it (SafetyRails.check)
                order = await self.cex.place_limit_ioc(
                    cex_symbol, cex_side, size, limit, client_id=client_oid, closing=True
                )
            except OrderRejected as exc:
                # The exchange answered: this order does not exist. A rate
                # limit is the one refusal worth repeating.
                outcome.reason = f"the exchange refused the hedge: {exc}"
                logger.warning("CEX leg attempt %d refused: %s", attempt + 1, exc)
                if exc.rate_limited and attempt < CEX_RETRIES:
                    await asyncio.sleep(CEX_RETRY_DELAY)
                    continue
                return "", False, None
            except Exception as exc:  # noqa: BLE001 - may have been sent: fate unknown
                logger.warning("CEX leg attempt %d has no answer: %s", attempt + 1, exc)
                lookup = await self._locate(client_oid, cex_symbol)
                if lookup.state == FOUND:
                    outcome.reason = ""
                    return str(lookup.order.get("id") or ""), False, None
                outcome.reason = (
                    f"the hedge {client_oid} was sent with no answer ({exc}) and could not "
                    f"be found: {lookup.detail}. It may have filled; it was not sent again"
                )
                return "", True, None
            if getattr(order, "dry", False):
                # A settled swap hedged by a rehearsal: nothing was sent, so
                # the position the swap opened is open. The arming check in
                # run() keeps a configured runner from getting here.
                outcome.reason = "the hedge was only rehearsed after a real swap"
                return "", False, None
            return order.order_id, False, order
        return "", False, None

    async def _locate(self, client_oid: str, cex_symbol: str) -> OrderLookup:
        """Look for an order whose answer was lost, a few times, a moment apart.

        ``FOUND`` as soon as either the clientOid lookup or the market's
        done orders show it; otherwise ``UNKNOWN``.  Only the finding is
        used: the order's fill is then read by its id like any other.
        """
        last = OrderLookup(UNKNOWN, detail="not looked up")
        for attempt in range(CEX_LOOKUPS):
            if attempt:
                await asyncio.sleep(CEX_LOOKUP_DELAY)
            try:
                last = await self.cex.find_order(client_oid, cex_symbol)
            except Exception as exc:  # noqa: BLE001 - a failed lookup proves nothing
                last = OrderLookup(UNKNOWN, detail=f"{type(exc).__name__}: {exc}")
            if last.state == FOUND:
                return last
        return OrderLookup(UNKNOWN, detail=last.detail)

    # -- what the swap delivered ---------------------------------------------

    async def _measure(self, plan: SwapPlan, dex: SwapResult) -> None:
        """Measure the delivery, unless the swap's result already carries it.

        An error leaves it unmeasured, which the cycle already handles (it
        hedges the simulation and ends exposed).  An interruption is let
        through to the guard in ``run``, which records the settled swap as
        exposure and halts: before, it escaped from inside ``execute`` with
        nothing written.
        """
        if dex.delivered_out_raw is not None or dex.delivery_source:
            return
        try:
            await self.trader.measure_delivery(plan, dex)
        except Exception as exc:  # noqa: BLE001 - the swap is mined; an unknown amount, not a crash
            dex.delivered_out_raw = None
            dex.delivery_source = f"not measured: {type(exc).__name__}: {exc}"

    @staticmethod
    def _delivery(outcome: CycleOutcome, plan: SwapPlan) -> int:
        """What the swap put in the wallet, raw; flags what cannot be trusted.

        The hedge closes what arrived, not what was simulated: the pool moves
        between the simulation and the block, and a token that takes a cut
        in transfer delivers less than any router minimum sees.  A delivery
        that was not measured falls back to the simulation -- the closest
        estimate, so the likely position is still closed -- but the cycle
        then ends exposed, because its remainder cannot be known.  One below
        the plan's minimum, which the router enforced on the pool's output,
        means the token itself kept a share: the cycle is booked at what
        arrived and the bot stops, since every later trade would repeat it.
        """
        dex = outcome.dex
        delivered = dex.delivered_out_raw
        if delivered is None:
            outcome.delivery_flag = (
                f"what swap {dex.tx_hash} delivered was not measured "
                f"({dex.delivery_source or 'no measurement'}); the hedge was sized on the "
                f"simulated {dex.simulated_out_raw}. Check the wallet's balance"
            )
            outcome.delivered_raw = None
            return dex.simulated_out_raw
        outcome.delivered_raw = delivered
        if delivered < plan.min_out_raw:
            outcome.delivery_flag = (
                f"swap {dex.tx_hash} delivered {delivered}, below the {plan.min_out_raw} "
                "minimum the router enforced on the pool's output: the token keeps a "
                "share in transfer, so its cost is not what the plan assumed"
            )
        return delivered

    def _flag_delivery(self, outcome: CycleOutcome) -> None:
        """Booked, but stop: the delivery says the model of this token is wrong."""
        outcome.reason = outcome.delivery_flag
        logger.error("DELIVERY: %s", outcome.delivery_flag)
        if self.rails is not None:
            self.rails.record("delivery", outcome.as_dict())
            self.rails.halt(outcome.delivery_flag)

    # -- the books ----------------------------------------------------------

    def _settle(
        self,
        outcome: CycleOutcome,
        fill: Fill,
        cex_side: str,
        cex_base: str,
        cex_quote: str,
        cex_price: float,
        dex_quote_usd: float,
        gas_usd: float,
        prices_usd: dict[str, float],
    ) -> CycleOutcome:
        """Both legs done: book the cycle at what the venues reported."""
        outcome.complete = True
        outcome.reason = ""
        try:
            outcome.pnl_usd = self._realised_pnl(
                fill, outcome.residual_base, cex_side, cex_base, cex_quote,
                cex_price, dex_quote_usd, gas_usd, prices_usd,
            )
        except (UnsafePlan, ArithmeticError, ValueError) as exc:
            # Both legs happened; only the books failed. The position stays
            # open and the bot stops, because the loss limit cannot see what
            # this cycle cost.
            outcome.reason = f"cycle complete but its P&L cannot be booked: {exc}"
            journal.event("cycle_pnl", booked=False, error=str(exc))
            if self.rails is not None:
                self.rails.record("unbooked", outcome.as_dict())
                self.rails.halt(outcome.reason)
            return outcome
        # the same arithmetic as the booking, so the parts add up to it exactly
        journal.event("cycle_pnl", booked=True, pnl_usd=outcome.pnl_usd, cex_side=cex_side, cex_base=cex_base,
                      cex_quote=cex_quote, cex_price=cex_price, prices_usd=prices_usd,
                      residual_base=outcome.residual_base, **self._pnl_parts(
                          fill, outcome.residual_base, cex_side, cex_base, cex_quote,
                          cex_price, dex_quote_usd, gas_usd, prices_usd))
        if self.rails is not None:
            self.rails.note_settled(outcome.pnl_usd)
            self.rails.record("cycle", outcome.as_dict())
        return outcome

    def _unknown_swap(self, outcome: CycleOutcome, plan: SwapPlan) -> CycleOutcome:
        """A transaction went out and nobody knows what became of it.

        Nothing is hedged.  Hedging a swap that never ran opens the very
        position the hedge exists to close, and not hedging one that did
        leaves it open: neither is a guess to make for a human, so the
        position stays on the books, the note names the transaction and
        its nonce, and the bot stops.  When the swap itself was never sent
        -- an approval ahead of it is the unknown -- nothing is held, but
        the next transaction would queue behind that one, so it stops too.
        """
        dex = outcome.dex
        outcome.reason = dex.reason or "the transaction's outcome is unknown"
        if dex.sent:
            outcome.exposed = True
            moved = "bought" if plan.buys_base else "sold"
            outcome.exposure_note = (
                f"swap {dex.tx_hash} (nonce {dex.nonce}) on {plan.chain} was sent and "
                f"its outcome is unknown: {dex.reason}. If it was mined it {moved} "
                "the traded token and nothing hedged it. Look it up by hash before "
                "doing anything else"
            )
            logger.error("EXPOSED: %s", outcome.exposure_note)
        if self.rails is not None:
            self.rails.record("exposed" if dex.sent else "unknown", outcome.as_dict())
            self.rails.halt(outcome.exposure_note or outcome.reason)
        return outcome

    def _exposed(
        self,
        outcome: CycleOutcome,
        plan: SwapPlan,
        cex_symbol: str,
        cex_side: str,
        cex_base: str,
        unknown: bool,
    ) -> CycleOutcome:
        """Record exactly what is held, and stop for a human."""
        outcome.exposed = True
        outcome.hedge_unknown = unknown
        tx = outcome.dex.tx_hash if outcome.dex else ""
        if outcome.delivered_raw is not None and outcome.delivered_raw <= 0 and not outcome.hedge_size:
            outcome.exposure_note = (
                f"swap {tx} settled on {plan.chain} and delivered nothing measurable: "
                f"{outcome.delivery_flag}. Nothing was hedged. Check the wallet before "
                "doing anything else"
            )
        elif unknown:
            outcome.exposure_note = (
                f"swap {tx} settled on {plan.chain}; the {cex_side} of "
                f"{outcome.hedge_size} {cex_base} on {cex_symbol} (clientOid "
                f"{outcome.cex_client_oid}, order {outcome.cex_order_id or 'unknown'}) "
                "is unknown: it may have filled. Look it up before doing anything else"
            )
        elif outcome.cex_order_id:
            outcome.exposure_note = (
                f"swap {tx} settled on {plan.chain}; the {cex_side} of "
                f"{outcome.hedge_size} {cex_base} on {cex_symbol} (order "
                f"{outcome.cex_order_id}) left {outcome.residual_base} {cex_base} "
                f"unhedged (${outcome.residual_usd:,.2f}): the position is open"
            )
        elif not outcome.hedge_size:
            # Stopped before the delivery was known: nothing was hedged and
            # the amount held is whatever the wallet shows.
            outcome.exposure_note = (
                f"swap {tx} settled on {plan.chain} and nothing hedged it: what it "
                f"delivered was not measured ({outcome.reason or 'stopped first'}). The "
                f"position is open. Read the wallet's balance of {cex_base} before "
                "anything else"
            )
        else:
            outcome.exposure_note = (
                f"swap {tx} settled on {plan.chain} but the {cex_side} of "
                f"{outcome.hedge_size} {cex_base} on {cex_symbol} did not: the "
                "position is open and unhedged"
            )
        if outcome.delivery_flag and outcome.delivery_flag not in outcome.exposure_note:
            outcome.exposure_note += f". Also: {outcome.delivery_flag}"
        logger.error("EXPOSED: %s", outcome.exposure_note)
        if self.rails is not None:
            self.rails.record("exposed", outcome.as_dict())
            self.rails.halt(outcome.exposure_note)
        return outcome

    def _interrupted(
        self,
        outcome: CycleOutcome,
        plan: SwapPlan,
        cex_symbol: str,
        cex_side: str,
        cex_base: str,
        exc: BaseException,
    ) -> None:
        """The hedge leg stopped part way: record what may be held, and halt.

        Called with any exception, ``KeyboardInterrupt`` and a cancelled task
        included, that escapes the hedge leg after the swap settled -- the
        delivery's measurement, the hedge, or the booking.  A
        cycle already booked or already recorded as exposed needs nothing
        more.  Otherwise the hedge may have been sent as soon as its
        clientOid exists, and until its fill has been read it is unknown.
        The caller re-raises.
        """
        if outcome.exposed or (outcome.complete and outcome.pnl_usd is not None):
            return
        unknown = bool(outcome.cex_client_oid) and not outcome.fill
        outcome.reason = (
            f"interrupted after the swap settled ({type(exc).__name__}: {exc})"
            + (f"; {outcome.reason}" if outcome.reason else "")
        )
        try:
            self._exposed(outcome, plan, cex_symbol, cex_side, cex_base, unknown)
        except BaseException as failure:  # noqa: BLE001 - the original is re-raised
            logger.error("could not record the interrupted cycle: %s", failure)
            if self.rails is not None:
                self.rails.halt(f"interrupted after the swap settled: {outcome.reason}")

    @staticmethod
    def _realised_pnl(
        fill: Fill,
        residual_base: Decimal,
        cex_side: str,
        cex_base: str,
        cex_quote: str,
        cex_price: float,
        dex_quote_usd: float,
        gas_usd: float,
        prices_usd: dict[str, float],
    ) -> float:
        """Dollars in minus dollars out, from what each venue reports.

        The exchange's funds and fee are its own figures for this order.
        A remainder under dust is inventory, marked at the decided price:
        held after a sell hedge, owed after a buy.  A fee in a currency
        that cannot be priced raises rather than being booked as free,
        since a loss limit fed a missing cost stops too late.
        """
        parts = CycleRunner._pnl_parts(
            fill, residual_base, cex_side, cex_base, cex_quote, cex_price, dex_quote_usd, gas_usd, prices_usd
        )
        return (parts["dex_usd"] + parts["cex_usd"] - parts["fee_usd"] - parts["gas_usd"]
                + parts["residual_usd"])

    @staticmethod
    def _pnl_parts(
        fill: Fill,
        residual_base: Decimal,
        cex_side: str,
        cex_base: str,
        cex_quote: str,
        cex_price: float,
        dex_quote_usd: float,
        gas_usd: float,
        prices_usd: dict[str, float],
    ) -> dict[str, float]:
        """The realised P&L's parts in dollars, signed as money in: the swap's
        quote flow, the hedge's quote flow, the fee and the gas (both costs,
        subtracted), and the remainder marked at the decided price."""
        quote_usd = prices_usd[cex_quote]
        funds = float(fill.funds) * quote_usd
        cex_quote_flow = funds if cex_side == "sell" else -funds
        fee = float(fill.fee)
        fee_currency = fill.fee_currency or cex_quote
        if fee_currency == cex_quote:
            fee_usd = fee * quote_usd
        elif fee_currency == cex_base:
            fee_usd = fee * cex_price * quote_usd
        elif (prices_usd.get(fee_currency) or 0.0) > 0:
            fee_usd = fee * prices_usd[fee_currency]
        else:
            raise UnsafePlan(f"the exchange charged its fee in {fee_currency}, which has no price")
        residual = float(residual_base) * cex_price * quote_usd
        residual_flow = residual if cex_side == "sell" else -residual
        return {"dex_usd": dex_quote_usd, "cex_usd": cex_quote_flow, "fee_usd": fee_usd, "gas_usd": gas_usd,
                "residual_usd": residual_flow}
