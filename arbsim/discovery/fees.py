"""Correct every route's DEX fee from the chain before anything trades.

A measurement across the whole universe found the fee table wrong for 49 of
128 pools, by up to 75 basis points, in both directions:

    uniswap v3 on ethereum      assumed 30    actually 100   +70
    pancakeswap v3 on bsc       assumed 25    actually   1   -24
    uniswap v3 on arbitrum      assumed 30    actually   5   -25
    aerodrome on base           assumed 30    actually 100   +70

The overstatements manufactured profit that was never there; the
understatements hid routes that were cheaper than we believed and therefore
better.  Either way the number was a guess, and the pool knows the answer.

Reading it at chain-confirmation time was not enough.  Confirmation happens
to a handful of routes per cycle, so a route's screening threshold, its
break-even and everything the report says about it all ran on the table
value until the cycle it happened to be confirmed in -- and reverted on the
next feed refresh.  The fee belongs to the pool, not to the moment, so it is
resolved once at start-up for the whole universe and carried from there.

Two families answer, by different means:

``v3``
    A concentrated pool declares its tier through ``fee()``, in hundredths
    of a basis point.

``solidly``
    A Solidly factory sets a fee per pool, read through
    ``getFee(pool, stable)`` in basis points.  Aerodrome's volatile pools
    charge 100 bps where the table said 30.

A plain constant-product pool has no such function and the venue's fixed fee
is genuinely correct for it, so it is left alone.  A pool that cannot be
read at all keeps the table value and is counted, because an unverified fee
is worth knowing about even when it cannot be improved.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace

from ..core.models import Route

logger = logging.getLogger(__name__)

MAX_CONCURRENT_READS = 8
"""Bounded for the same reason the tax probe is: failing to read a fee must
not be caused by the way we asked for it."""


@dataclass
class FeeAudit:
    """What was corrected, what was already right, and what could not be read."""

    corrected: list[tuple[str, float, float]] = field(default_factory=list)
    unchanged: int = 0
    unreadable: list[str] = field(default_factory=list)

    @property
    def worst_bps(self) -> float:
        if not self.corrected:
            return 0.0
        return max(abs(new - old) for _, old, new in self.corrected)

    def summary(self) -> str:
        if not self.corrected:
            return f"fees: {self.unchanged} already correct, {len(self.unreadable)} unread"
        return (
            f"fees: {len(self.corrected)} corrected (worst {self.worst_bps:.0f} bps), "
            f"{self.unchanged} already correct, {len(self.unreadable)} unread"
        )


class PoolFeeReader:
    """Replaces assumed venue fees with the fee each pool declares."""

    def __init__(self, rpc) -> None:
        self.rpc = rpc
        self.audit = FeeAudit()

    async def apply(self, routes: list[Route]) -> list[Route]:
        """Return the routes with chain-declared fees where one exists.

        Routes are rebuilt rather than mutated so a caller holding the old
        list sees the old fees, which makes the correction visible in a diff
        rather than silently retroactive.
        """
        if self.rpc is None or not routes:
            return routes

        # One read per pool: several routes commonly share one.
        pools: dict[str, tuple[str, str]] = {}
        for route in routes:
            chain = route.pool.chain_id
            address = route.pool.pair_address
            if address and self.rpc.supports(chain):
                pools[f"{chain}:{address.lower()}"] = (chain, address)

        limiter = asyncio.Semaphore(MAX_CONCURRENT_READS)
        declared: dict[str, float | None] = {}

        async def read(key: str, chain: str, address: str) -> None:
            async with limiter:
                try:
                    identity = await self.rpc.identity(chain, address)
                except Exception as exc:  # noqa: BLE001 - one pool, not the run
                    logger.debug("cannot read fee for %s: %s", key, exc)
                    declared[key] = None
                    return
                declared[key] = identity.fee_bps if identity is not None else None

        logger.info("reading declared fees for %d pool(s)", len(pools))
        await asyncio.gather(
            *(read(key, chain, address) for key, (chain, address) in pools.items())
        )

        corrected: list[Route] = []
        for route in routes:
            key = f"{route.pool.chain_id}:{route.pool.pair_address.lower()}"
            fee_bps = declared.get(key)
            if fee_bps is None:
                if key in declared:
                    self.audit.unreadable.append(route.token_symbol)
                corrected.append(route)
                continue

            old_bps = route.pool.fee * 10_000.0
            if abs(fee_bps - old_bps) <= 0.01:
                self.audit.unchanged += 1
                # Still mark it: the fee is now known rather than assumed.
                corrected.append(
                    replace(route, pool=replace(route.pool, fee_source="declared"))
                )
                continue

            self.audit.corrected.append((route.token_symbol, old_bps, fee_bps))
            logger.info(
                "%s on %s: fee %.1f -> %.1f bps",
                route.token_symbol,
                route.pool.chain_id,
                old_bps,
                fee_bps,
            )
            corrected.append(
                replace(
                    route,
                    pool=replace(
                        route.pool, fee=fee_bps / 10_000.0, fee_source="declared"
                    ),
                )
            )
        return corrected
