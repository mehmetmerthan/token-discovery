"""Run both legs of an arbitrage, and survive the half that fails.

The simulator settles a cycle atomically: both legs execute, or neither is
attempted.  Nothing on a real venue works that way.  A DEX swap takes
seconds and can revert; a CEX order fills in milliseconds and cannot be
recalled.  Between them lies the only genuinely new risk in going live --
**leg risk**, where one side of the trade happens and the other does not,
leaving inventory nobody asked for and an unhedged position.

Two decisions shape everything here.

*The slow, uncertain leg goes first.*  The swap is the leg that can revert,
that takes seconds, and whose failure is free.  Running it first means a
revert costs gas and nothing else: no position is opened and there is
nothing to unwind.  Running the CEX first would mean every DEX revert left
an unwanted position, converting a free failure into an expensive one.

*A half-done cycle halts the bot.*  When the swap succeeds and the CEX leg
does not, we are holding inventory.  The tempting response -- unwind
automatically -- is how a bad minute becomes a bad day: the unwind is
itself a market order into whatever just moved against us, and if it also
fails the retry loop is now trading blind.  The CEX leg is retried a
bounded number of times, because it is a market order on a liquid pair and
the usual failure is transient, and after that the position is recorded
precisely and the bot stops for a human.

*A finished cycle is booked at what the venues report.*  The rails' daily
loss limit reads realised P&L, and the only way a position slot is freed is
``note_settled`` with that P&L: the quote spent or received on chain, the
funds the exchange reports for the fill, its fee, and the gas, each priced
in dollars from prices the caller supplies fresh for the cycle.  A cycle
whose costs cannot be priced is refused before it starts, because a P&L
that cannot be computed leaves the loss limit blind.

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

from .evm_trade import EvmTrader, SwapPlan, SwapResult, UnsafePlan
from .kucoin_trade import (
    ABSENT,
    FOUND,
    UNKNOWN,
    OrderLookup,
    OrderRejected,
    new_client_oid,
    to_decimal,
)
from .safety import LimitBreached, TradingHalted

logger = logging.getLogger(__name__)

CEX_RETRIES = 2
"""Bounded. A market order on a liquid pair usually fails for a transient
reason; retrying forever turns one stuck leg into an unbounded loop.  A
retry is only ever a resend of the same clientOid, and only after the
exchange has said it has no such order."""

CEX_RETRY_DELAY = 1.0

CEX_LOOKUPS = 3
"""How many times a lost order is looked up before its fate is unknown."""

CEX_LOOKUP_DELAY = 1.0
"""Seconds between lookups: long enough for an accepted order to become
visible, short enough that an unhedged position is not left waiting."""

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


@dataclass
class CycleOutcome:
    """What happened, in enough detail to act on a partial failure.

    ``exposed`` is the field that matters.  Every other field describes a
    trade; this one says whether we are holding something we did not
    intend to hold, which is the state a human has to resolve.
    """

    direction: str = ""
    dex: SwapResult | None = None
    cex_order_id: str = ""
    cex_client_oid: str = ""
    cex_filled: bool = False
    fill: dict = field(default_factory=dict)
    pnl_usd: float | None = None
    complete: bool = False
    exposed: bool = False
    exposure_note: str = ""
    reason: str = ""
    started_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        return {
            "direction": self.direction,
            "dex_tx": self.dex.tx_hash if self.dex else "",
            "dex_succeeded": bool(self.dex and self.dex.succeeded),
            "cex_order_id": self.cex_order_id,
            "cex_client_oid": self.cex_client_oid,
            "cex_filled": self.cex_filled,
            "fill": self.fill,
            "pnl_usd": self.pnl_usd,
            "complete": self.complete,
            "exposed": self.exposed,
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
        outcome = CycleOutcome(direction=direction)

        if direction not in (Direction.BUY_DEX_SELL_CEX, Direction.BUY_CEX_SELL_DEX):
            raise UnsafePlan(f"unknown direction {direction!r}")
        buys_on_dex = direction == Direction.BUY_DEX_SELL_CEX
        if plan.buys_base != buys_on_dex:
            raise UnsafePlan(
                f"a {direction} cycle needs a swap that "
                f"{'buys' if buys_on_dex else 'sells'} the traded token"
            )
        cex_side = "sell" if buys_on_dex else "buy"
        cex_base, cex_quote = _symbol_parts(cex_symbol)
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
        problem = await self._hedge_refusal(plan, cex_symbol, cex_side, cex_price, buys_on_dex)
        if problem:
            outcome.reason = f"hedge cannot be placed: {problem}"
            return outcome

        # -- leg one: the swap, which may revert for free -------------------
        try:
            outcome.dex = await self.trader.execute(plan, notional_usd)
        except (UnsafePlan, LimitBreached, TradingHalted) as exc:
            outcome.reason = f"swap refused: {exc}"
            return outcome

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
        # From here a failure leaves a position. The swap has settled.
        base_decimals = await self.trader.decimals(plan.chain, plan.base_token)
        quote_decimals = await self.trader.decimals(plan.chain, plan.quote_token)
        if buys_on_dex:
            base_moved = _to_units(outcome.dex.simulated_out_raw, base_decimals)
            dex_quote_usd = -float(_to_units(plan.amount_in_raw, quote_decimals)) * plan.quote_usd
        else:
            base_moved = _to_units(plan.amount_in_raw, base_decimals)
            dex_quote_usd = (
                float(_to_units(outcome.dex.simulated_out_raw, quote_decimals)) * plan.quote_usd
            )

        # One clientOid for this hedge, whatever happens to the attempts to
        # place it: a resend is the same order, never a second one.
        client_oid = new_client_oid()
        outcome.cex_client_oid = client_oid
        order_id = ""
        unknown = False
        for attempt in range(1 + CEX_RETRIES):
            try:
                order = await self.cex.place_market_order(
                    symbol=cex_symbol,
                    side=cex_side,
                    size_base=float(base_moved) if cex_side == "sell" else None,
                    funds_usd=float(base_moved) * cex_price if cex_side == "buy" else None,
                    client_id=client_oid,
                )
            except OrderRejected as exc:
                # The exchange answered: this order does not exist. A rate
                # limit is the one refusal worth repeating.
                outcome.reason = f"the exchange refused the hedge: {exc}"
                logger.warning("CEX leg attempt %d refused: %s", attempt + 1, exc)
                if exc.rate_limited and attempt < CEX_RETRIES:
                    await asyncio.sleep(CEX_RETRY_DELAY)
                    continue
                break
            except Exception as exc:  # noqa: BLE001 - sent, fate unknown
                logger.warning(
                    "CEX leg attempt %d/%d has no answer: %s", attempt + 1, 1 + CEX_RETRIES, exc
                )
                outcome.reason = f"cex leg failed: {exc}"
                lookup = await self._locate(client_oid)
                if lookup.state == FOUND:
                    order_id = str(lookup.order.get("id") or "")
                    break
                if lookup.state == UNKNOWN:
                    unknown = True
                    outcome.reason = (
                        f"the hedge {client_oid} may or may not exist: {lookup.detail}"
                    )
                    break
                if attempt < CEX_RETRIES:
                    await asyncio.sleep(CEX_RETRY_DELAY)
                continue
            if getattr(order, "dry", False):
                outcome.cex_order_id = order.order_id
                outcome.complete = True
                outcome.reason = "dry run"
                return outcome
            order_id = order.order_id
            break

        fill_error = ""
        if order_id:
            outcome.cex_order_id = order_id
            try:
                outcome.fill = await self.cex.order_status(order_id)
            except Exception as exc:  # noqa: BLE001 - placed, fill unknown
                fill_error = f"{type(exc).__name__}: {exc}"
        if order_id and not fill_error:
            outcome.cex_filled = True
            outcome.complete = True
            outcome.reason = ""
            try:
                outcome.pnl_usd = self._realised_pnl(
                    outcome.fill, cex_side, cex_base, cex_quote, cex_price,
                    dex_quote_usd, gas_usd, prices_usd,
                )
            except (UnsafePlan, ArithmeticError, ValueError) as exc:
                # Both legs happened; only the books failed. The position
                # stays open and the bot stops, because the loss limit
                # cannot see what this cycle cost.
                outcome.reason = f"cycle complete but its P&L cannot be booked: {exc}"
                if self.rails is not None:
                    self.rails.record("unbooked", outcome.as_dict())
                    self.rails.halt(outcome.reason)
                return outcome
            if self.rails is not None:
                self.rails.note_settled(outcome.pnl_usd)
                self.rails.record("cycle", outcome.as_dict())
            return outcome
        if fill_error:
            unknown = True
            outcome.reason = f"hedge {order_id} was placed but its fill is unknown: {fill_error}"

        # -- the state this module exists for -------------------------------
        outcome.exposed = True
        if unknown:
            outcome.exposure_note = (
                f"swap {outcome.dex.tx_hash} settled on {plan.chain}; the {cex_side} "
                f"of {base_moved} {cex_base} on {cex_symbol} (clientOid {client_oid}) "
                "is unknown: it may have filled. Look it up before doing anything else"
            )
        else:
            outcome.exposure_note = (
                f"swap {outcome.dex.tx_hash} settled on {plan.chain} but the "
                f"{cex_side} of {base_moved} {cex_base} on {cex_symbol} "
                f"did not: the position is open and unhedged"
            )
        logger.error("EXPOSED: %s", outcome.exposure_note)
        if self.rails is not None:
            self.rails.record("exposed", outcome.as_dict())
            self.rails.halt(outcome.exposure_note)
        return outcome

    async def _hedge_refusal(
        self,
        plan: SwapPlan,
        cex_symbol: str,
        cex_side: str,
        cex_price: float,
        buys_on_dex: bool,
    ) -> str:
        """Why the hedge this swap implies could not be placed, or ``""``.

        Sized at the least the swap can move: its minimum output when it
        buys on chain, its exact input when it sells.  Anything that stops
        the check -- rules that cannot be read, decimals the chain will not
        give -- is itself a refusal, since the alternative is finding out
        after the swap.
        """
        try:
            rules = await self.cex.symbol_rules(cex_symbol)
            base_decimals = await self.trader.decimals(plan.chain, plan.base_token)
            least = plan.min_out_raw if buys_on_dex else plan.amount_in_raw
            size = rules.round_size(_to_units(least, base_decimals))
            price = to_decimal(cex_price)
            if cex_side == "sell":
                return rules.refusal(size=size, price=price)
            return rules.refusal(funds=rules.round_funds(size * price))
        except Exception as exc:  # noqa: BLE001 - nothing is spent yet; refuse
            return f"{type(exc).__name__}: {exc}"

    async def _locate(self, client_oid: str) -> OrderLookup:
        """Find out whether an order whose answer was lost exists.

        ``ABSENT`` only after the exchange has said so twice, a moment
        apart: an order just accepted can take that long to become visible
        to the lookup, and resending on the first "no such order" would
        place a second one.  Anything else inconclusive is ``UNKNOWN``.
        """
        absent = 0
        last = OrderLookup(UNKNOWN, detail="not looked up")
        for attempt in range(CEX_LOOKUPS):
            if attempt:
                await asyncio.sleep(CEX_LOOKUP_DELAY)
            try:
                last = await self.cex.find_order(client_oid)
            except Exception as exc:  # noqa: BLE001 - a failed lookup proves nothing
                last = OrderLookup(UNKNOWN, detail=f"{type(exc).__name__}: {exc}")
            if last.state == FOUND:
                return last
            if last.state == ABSENT:
                absent += 1
                if absent >= 2:
                    return last
            else:
                absent = 0
        if last.state == ABSENT:
            return OrderLookup(UNKNOWN, detail="absent only once: " + last.detail)
        return last

    @staticmethod
    def _realised_pnl(
        fill: dict,
        cex_side: str,
        cex_base: str,
        cex_quote: str,
        cex_price: float,
        dex_quote_usd: float,
        gas_usd: float,
        prices_usd: dict[str, float],
    ) -> float:
        """Dollars in minus dollars out, from what each venue reports.

        The exchange's fee is priced in whatever currency it was charged
        in; one that cannot be priced raises rather than being booked as
        free, since a loss limit fed a missing cost stops too late.
        """
        quote_usd = prices_usd[cex_quote]
        funds = float(Decimal(str(fill.get("dealFunds") or "0"))) * quote_usd
        cex_quote_flow = funds if cex_side == "sell" else -funds
        fee = float(Decimal(str(fill.get("fee") or "0")))
        fee_currency = str(fill.get("feeCurrency") or cex_quote).upper()
        if fee_currency == cex_quote:
            fee_usd = fee * quote_usd
        elif fee_currency == cex_base:
            fee_usd = fee * cex_price * quote_usd
        elif (prices_usd.get(fee_currency) or 0.0) > 0:
            fee_usd = fee * prices_usd[fee_currency]
        else:
            raise UnsafePlan(f"the exchange charged its fee in {fee_currency}, which has no price")
        return dex_quote_usd + cex_quote_flow - fee_usd - gas_usd
