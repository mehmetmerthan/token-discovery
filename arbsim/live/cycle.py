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

Nothing here decides *whether* to trade.  It carries out a cycle the rails
have approved, and reports exactly what happened -- including, above all,
when it does not know.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from .evm_trade import EvmTrader, SwapPlan, SwapResult, UnsafePlan

logger = logging.getLogger(__name__)

CEX_RETRIES = 2
"""Bounded. A market order on a liquid pair usually fails for a transient
reason; retrying forever turns one stuck leg into an unbounded loop."""

CEX_RETRY_DELAY = 1.0


class Direction:
    """Which venue is bought and which is sold."""

    BUY_DEX_SELL_CEX = "buy_dex_sell_cex"
    BUY_CEX_SELL_DEX = "buy_cex_sell_dex"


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
    cex_filled: bool = False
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
            "cex_filled": self.cex_filled,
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
        notional_usd: float,
        cex_size_base: float | None = None,
        cex_funds_usd: float | None = None,
    ) -> CycleOutcome:
        """Swap first, then hedge on the CEX.

        ``cex_size_base`` and ``cex_funds_usd`` mirror KuCoin's own sizing:
        a sell knows its tokens, a buy knows its dollars.  Exactly one is
        required, and passing the wrong one for the side is refused rather
        than coerced -- a buy sized in tokens would spend an amount nobody
        computed.
        """
        outcome = CycleOutcome(direction=direction)

        cex_side = "sell" if direction == Direction.BUY_DEX_SELL_CEX else "buy"
        if cex_side == "sell" and cex_size_base is None:
            raise UnsafePlan("selling on the CEX needs the base size to sell")
        if cex_side == "buy" and cex_funds_usd is None:
            raise UnsafePlan("buying on the CEX needs the funds to spend")

        if self.rails is not None:
            halted, reason = self.rails.is_halted()
            if halted:
                outcome.reason = f"halted: {reason}"
                return outcome

        # -- leg one: the swap, which may revert for free -------------------
        try:
            outcome.dex = await self.trader.execute(plan, notional_usd)
        except UnsafePlan as exc:
            outcome.reason = f"swap refused: {exc}"
            return outcome

        if not outcome.dex.sent:
            # Not armed, or refused before broadcast. Nothing happened, so
            # there is nothing to hedge and nothing to unwind.
            outcome.reason = outcome.dex.reason or "swap not sent"
            return outcome

        if not outcome.dex.succeeded:
            outcome.reason = outcome.dex.reason or "swap did not succeed"
            return outcome

        # -- leg two: the hedge, which we are now committed to --------------
        # From here a failure leaves a position. The swap has settled.
        for attempt in range(1 + CEX_RETRIES):
            try:
                order = await self.cex.place_market_order(
                    symbol=cex_symbol,
                    side=cex_side,
                    size_base=cex_size_base if cex_side == "sell" else None,
                    funds_usd=cex_funds_usd if cex_side == "buy" else None,
                )
            except Exception as exc:  # noqa: BLE001 - any failure leaves us exposed
                logger.warning(
                    "CEX leg attempt %d/%d failed: %s", attempt + 1, 1 + CEX_RETRIES, exc
                )
                outcome.reason = f"cex leg failed: {exc}"
                if attempt < CEX_RETRIES:
                    await asyncio.sleep(CEX_RETRY_DELAY)
                continue

            outcome.cex_order_id = order.order_id
            outcome.cex_filled = not getattr(order, "dry", False)
            outcome.complete = True
            outcome.reason = "dry run" if getattr(order, "dry", False) else ""
            if self.rails is not None:
                self.rails.record("cycle", outcome.as_dict())
            return outcome

        # -- the state this module exists for -------------------------------
        outcome.exposed = True
        outcome.exposure_note = (
            f"swap {outcome.dex.tx_hash} settled on {plan.chain} but the "
            f"{cex_side} of {cex_size_base or cex_funds_usd} on {cex_symbol} "
            f"did not: the position is open and unhedged"
        )
        logger.error("EXPOSED: %s", outcome.exposure_note)
        if self.rails is not None:
            self.rails.record("exposed", outcome.as_dict())
            self.rails.halt(outcome.exposure_note)
        return outcome
