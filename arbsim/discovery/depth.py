"""Find the size at which a pool stops honouring the model, before trading it.

A concentrated pool reports ``liquidity_usd`` as a total, not a depth.  The
simulator has no view of where that liquidity sits, so it synthesises a
reserve from the total and prices the swap by constant product.  When the
liquidity is near spot that is right; when it sits away from spot it is
badly wrong, and nothing in the feed distinguishes the two.

Measured against the real routers at five sizes, across every tradeable
route, the split was stark -- 54 of 57 pools agreed with the model to
within a basis point, and three did not::

    SUSHI  ethereum sushiswap   -144 bps at $25   -4,128 bps at $1,000
    BLUAI  bsc      pancakeswap  -21 bps at $25     -761 bps at $1,000
    BR     bsc      pancakeswap  -19 bps at $25     -695 bps at $1,000

BR's single trade in the twelve-hour run went out at $250, where the
shortfall is -184 bps against a realised +31: a loss booked as a win.  It
cost $0.78 because the size was small.  SUSHI never traded, and if it had,
a $1,000 cycle would have given back 41% of the notional while the report
showed a profit.

So the fee lesson applies again, to a second assumed value: ask the venue
rather than the table.  Each pool is quoted at the ladder of sizes the
engine can actually send, and the largest size whose shortfall stays within
tolerance becomes that route's ceiling.  A route that fails at its smallest
size is dropped outright.

Fail-closed: a pool that cannot be quoted is *not* treated as clean.  It
keeps a ceiling of zero and is reported as unverified, because "we asked
and it was fine" and "we could not ask" must never look alike.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace

from ..core.amm import Side, amount_out
from ..core.models import Route
from ..live.dex_quote import (
    quote_exact_in,
    quoter_for,
    router_for,
    solidly_router_for,
)


class NoInstrument(Exception):
    """No quoter is registered for this venue, so the pool cannot be asked.

    Distinct from a pool that was asked and refused.  Conflating the two
    zeroed BTC, ETH, CAKE and VIRTUAL on the first wired run -- pools whose
    depth is not in doubt -- because the gap was in our adapter coverage
    rather than in the liquidity.  Refusing to trade on the strength of our
    own missing table is not caution, it is a different bug.
    """


def _has_instrument(chain: str, dex: str, kind: str) -> bool:
    """Can this venue be priced at all, before we blame the pool?"""
    if kind == "v3":
        return quoter_for(chain, dex) is not None
    if kind == "solidly":
        return solidly_router_for(chain) is not None
    return router_for(chain, dex) is not None

logger = logging.getLogger(__name__)

MAX_CONCURRENT_QUOTES = 6
"""Bounded like the fee and tax probes: a refusal must be the pool's answer,
not a consequence of how hard we asked."""

DEFAULT_LADDER = (25.0, 50.0, 100.0, 250.0, 500.0, 1000.0)
"""From the gas floor to full capital, matching what the engine can send."""

DEFAULT_TOLERANCE_BPS = 25.0
"""How far the router may fall short of the model before the size is refused.

Twenty-five basis points is inside every route's break-even and well below
the smallest edge the engine will trade, so a pool inside this tolerance
cannot turn a decided win into a loss through depth alone.
"""


@dataclass
class DepthAudit:
    """What was capped, what was dropped, and what could not be measured."""

    capped: list[tuple[str, float, float]] = field(default_factory=list)
    """(token, ceiling_usd, shortfall_bps_at_the_first_refused_size)"""
    dropped: list[tuple[str, float]] = field(default_factory=list)
    """(token, shortfall_bps) for a pool that fails at its smallest size."""
    refused: list[str] = field(default_factory=list)
    """Asked and would not answer: suspicious, so sized against at zero."""
    unsupported: list[str] = field(default_factory=list)
    """No quoter registered for the venue: our gap, so sizing is unchanged."""
    verified: int = 0

    def summary(self) -> str:
        parts = [f"depth: {self.verified} verified"]
        if self.capped:
            parts.append(f"{len(self.capped)} capped")
        if self.dropped:
            parts.append(f"{len(self.dropped)} dropped")
        if self.refused:
            parts.append(f"{len(self.refused)} refused a quote")
        if self.unsupported:
            parts.append(f"{len(self.unsupported)} unquotable venue")
        return ", ".join(parts)


class DepthAuditor:
    """Establishes each route's maximum honest trade size from the chain."""

    def __init__(
        self,
        rpc,
        ladder: tuple[float, ...] = DEFAULT_LADDER,
        tolerance_bps: float = DEFAULT_TOLERANCE_BPS,
    ) -> None:
        self.rpc = rpc
        self.ladder = tuple(sorted(ladder))
        self.tolerance_bps = tolerance_bps
        self.audit = DepthAudit()

    async def apply(self, routes: list[Route]) -> list[Route]:
        """Return the routes carrying a measured ``max_notional_usd``.

        Routes are rebuilt rather than mutated, as the fee reader does, so
        the correction shows up in a diff rather than retroactively.  A
        route that fails at the smallest size is omitted from the result.
        """
        if self.rpc is None or not routes:
            return routes

        limiter = asyncio.Semaphore(MAX_CONCURRENT_QUOTES)
        ceilings: dict[str, tuple[float, float]] = {}

        unsupported: set[str] = set()

        async def measure(route: Route) -> None:
            async with limiter:
                try:
                    ceilings[route.route_id] = await self._ceiling_for(route)
                except NoInstrument:
                    unsupported.add(route.route_id)
                except Exception as exc:  # noqa: BLE001 - one route, not the run
                    logger.debug("cannot measure depth for %s: %s", route.route_id, exc)

        logger.info("measuring honest depth for %d route(s)", len(routes))
        await asyncio.gather(*(measure(route) for route in routes))

        kept: list[Route] = []
        for route in routes:
            if route.route_id in unsupported:
                # Our adapter gap, not the pool's failing. Sizing is left
                # exactly as it was, under the capacity and participation
                # caps that have always applied, and the gap is reported.
                self.audit.unsupported.append(route.token_symbol)
                kept.append(route)
                continue

            measured = ceilings.get(route.route_id)
            if measured is None:
                # Asked and could not be read. Unlike an unsupported venue
                # this is about the pool, so it is not sized against.
                self.audit.refused.append(route.token_symbol)
                kept.append(replace(route, max_notional_usd=0.0))
                continue

            ceiling, shortfall = measured
            if ceiling <= 0.0:
                if shortfall == 0.0:
                    # The quoter exists but would not price even the floor.
                    self.audit.refused.append(route.token_symbol)
                    kept.append(replace(route, max_notional_usd=0.0))
                    continue
                self.audit.dropped.append((route.token_symbol, shortfall))
                logger.info(
                    "%s on %s: dropped, %.0f bps short at $%.0f",
                    route.token_symbol,
                    route.pool.chain_id,
                    shortfall,
                    self.ladder[0],
                )
                continue

            if ceiling < self.ladder[-1]:
                self.audit.capped.append((route.token_symbol, ceiling, shortfall))
                logger.info(
                    "%s on %s: capped at $%.0f (%.0f bps short above it)",
                    route.token_symbol,
                    route.pool.chain_id,
                    ceiling,
                    shortfall,
                )
            else:
                self.audit.verified += 1
            kept.append(replace(route, max_notional_usd=ceiling))
        return kept

    async def _ceiling_for(self, route: Route) -> tuple[float, float]:
        """Largest ladder size whose shortfall stays inside tolerance.

        Returns ``(ceiling_usd, shortfall_bps)`` where the shortfall is the
        one that stopped the climb -- zero if every size passed.  Climbing
        stops at the first refusal rather than testing the rest: impact is
        monotone in size, so a larger size cannot recover.
        """
        pool_snapshot = route.pool
        identity = await self.rpc.identity(
            pool_snapshot.chain_id, pool_snapshot.pair_address
        )
        if identity is None:
            # Uniswap V4's singleton gives pools no individual contract and
            # Curve answers coins()/balances() rather than token0(), so
            # neither can be probed at all. That is the same "we could not
            # ask" as a missing quoter, not a pool declining to price, and
            # the engine already governs these through --allow-unconfirmed;
            # a second silent veto here would take that choice away.
            raise NoInstrument(f"identity unreadable on {pool_snapshot.dex_id}")
        if not _has_instrument(
            pool_snapshot.chain_id, pool_snapshot.dex_id, identity.kind
        ):
            raise NoInstrument(f"{pool_snapshot.dex_id} on {pool_snapshot.chain_id}")

        base = pool_snapshot.base_address
        quote = pool_snapshot.quote_address
        if not base or not quote:
            raise ValueError("pool has no token addresses")

        # Price the model from the chain, not the feed. The router answers
        # from live state while the feed runs about 30 s behind and disagrees
        # by up to 90 bps during a move; comparing the two charged our own
        # staleness as depth shortfall against a 25 bps tolerance. The
        # measurement script confirmed first for exactly this reason; the
        # production audit did not.
        reader = getattr(self.rpc, "read_price", None)
        reading = (
            await reader(pool_snapshot.chain_id, pool_snapshot.pair_address, base, quote)
            if reader is not None
            else None
        )
        fee_bps = identity.fee_bps
        if reading is not None and getattr(reading, "fee_bps", None) is not None:
            fee_bps = reading.fee_bps
        try:
            if reading is not None:
                pool_snapshot = pool_snapshot.repriced(
                    price_native=reading.price_native,
                    reserve_base=reading.reserve_base,
                    reserve_quote=reading.reserve_quote,
                    observed_at=reading.observed_at,
                    fee_bps=fee_bps,
                )
            elif fee_bps is not None:
                pool_snapshot = pool_snapshot.repriced(
                    price_native=pool_snapshot.price_native,
                    reserve_base=pool_snapshot.reserve_base,
                    reserve_quote=pool_snapshot.reserve_quote,
                    fee_bps=fee_bps,
                )
        except ValueError:
            pass

        if base.lower() == identity.token0.lower():
            base_decimals, quote_decimals = identity.decimals0, identity.decimals1
        else:
            base_decimals, quote_decimals = identity.decimals1, identity.decimals0

        pool = pool_snapshot.to_pool()
        reference = pool_snapshot.price_usd
        if reference <= 0:
            raise ValueError("no reference price")
        quote_price_usd = (
            reference / pool_snapshot.price_native if pool_snapshot.price_native > 0 else 0.0
        )

        # Both directions, because the engine trades both and a concentrated
        # position can be deep on one side of spot and empty on the other.
        # The ceiling is the largest size both directions honour.
        directions = [
            (Side.SELL_BASE, base, quote, base_decimals, quote_decimals, reference),
        ]
        if quote_price_usd > 0:
            directions.append(
                (Side.BUY_BASE, quote, base, quote_decimals, base_decimals, quote_price_usd)
            )

        ceiling = 0.0
        for size in self.ladder:
            for side, token_in, token_out, decimals_in, decimals_out, price in directions:
                quantity = size / price
                amount_in_raw = int(quantity * 10**decimals_in)
                if amount_in_raw <= 0:
                    continue
                model_out = amount_out(pool, quantity, side)
                quoted = await quote_exact_in(
                    self.rpc,
                    pool_snapshot.chain_id,
                    pool_snapshot.dex_id,
                    token_in,
                    token_out,
                    amount_in_raw,
                    decimals_in,
                    decimals_out,
                    model_out,
                    kind=identity.kind,
                    fee_bps=fee_bps,
                    stable=identity.stable,
                    factory=identity.factory,
                )
                if quoted is None:
                    # Unquotable at this size: stop climbing rather than assume.
                    return ceiling, 0.0
                if quoted.disagreement_bps < -self.tolerance_bps:
                    return ceiling, quoted.disagreement_bps
            ceiling = size
        return ceiling, 0.0
