"""Run the whole live path against real venues, and place nothing.

The simulator's four core routes earn a ~40 bps edge that held steady across
a full day.  Every number behind that came from a model: the DEX leg priced
from ``getReserves()`` by the constant-product formula, the CEX leg walked
down a level-2 snapshot.  Both are good models and neither has been checked
against what the venues would actually have done.

Three things the pool model cannot see decide whether 40 bps is real:

* the router may split a swap across pools or hop through an intermediate,
  giving a *better* price than the single pool we watched;
* fee tiers and hooks a pool advertises but the feed does not expose;
* transfer taxes and rebasing, which change what arrives rather than what
  the formula says leaves.

So this asks both venues the question we would ask them when trading -- the
router via ``getAmountsOut``, KuCoin via its own book -- and records the
disagreement against what the simulator assumed.  Nothing is signed and
nothing is sent.  If the router systematically pays less than the model by
more than the edge, the edge was never there, and learning that costs a few
hours rather than a position.

The output is one row per observation, so the comparison can be analysed
the way the persistence study was, rather than collapsed into a verdict
that hides its own distribution.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..core.amm import Side, amount_out, spot_price
from ..core.models import Strategy
from ..sim.quoting import breakeven_spread_bps, reference_price_usd
from .dex_quote import quote_exact_in

logger = logging.getLogger(__name__)


@dataclass
class ShadowObservation:
    """One comparison of model against venue, for a single route."""

    timestamp: float
    route_id: str
    token: str
    chain: str
    dex: str
    notional_usd: float
    model_reference: float
    cex_bid: float
    cex_ask: float
    edge_bps: float
    breakeven_bps: float
    model_out: float = 0.0
    router_out: float = 0.0
    disagreement_bps: float = 0.0
    quoted: bool = False
    pool_kind: str = ""
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "t": round(self.timestamp, 3),
            "route": self.route_id,
            "token": self.token,
            "chain": self.chain,
            "dex": self.dex,
            "notional": round(self.notional_usd, 2),
            "reference": self.model_reference,
            "bid": self.cex_bid,
            "ask": self.cex_ask,
            "edge_bps": round(self.edge_bps, 4),
            "breakeven_bps": round(self.breakeven_bps, 4),
            "model_out": self.model_out,
            "router_out": self.router_out,
            "disagreement_bps": round(self.disagreement_bps, 4),
            "quoted": self.quoted,
            "pool_kind": self.pool_kind,
            "note": self.note,
        }


@dataclass
class ShadowRun:
    """Accumulated observations and why any were skipped."""

    observations: int = 0
    quoted: int = 0
    skipped: dict = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def _edge_bps(reference: float, bid: float, ask: float) -> float:
    """The engine's screening calculation, reproduced exactly.

    Measuring against a different definition of "gap" would describe
    something other than what the simulator trades.
    """
    if reference <= 0 or bid <= 0 or ask <= 0:
        return 0.0
    return max(
        (bid / reference - 1.0) * 10_000.0,
        (1.0 - ask / reference) * 10_000.0,
    )


async def observe_route(
    route,
    pool_snapshot,
    bridge_price_usd: float,
    bid: float,
    ask: float,
    notional_usd: float,
    config,
    rpc,
    run: ShadowRun,
) -> ShadowObservation | None:
    """Compare the model's swap output against the router's, for one route.

    The swap quoted is the DEX leg at the size the engine would actually
    send: selling base into the pool, which is the direction a
    buy-CEX-sell-DEX cycle takes and the one the break-even is computed on.
    """
    # Identity first: it carries the pool family and its declared fee tier,
    # and the model must be priced with the real fee or the comparison
    # measures our old mistake rather than the venue. TUT read -73.6 bps
    # against the quoter purely because the model still used 25 bps where
    # the pool charges 100.
    identity = await rpc.identity(pool_snapshot.chain_id, pool_snapshot.pair_address)
    if identity is not None and identity.fee_bps is not None:
        try:
            pool_snapshot = pool_snapshot.repriced(
                price_native=pool_snapshot.price_native,
                reserve_base=pool_snapshot.reserve_base,
                reserve_quote=pool_snapshot.reserve_quote,
                fee_bps=identity.fee_bps,
            )
            # break_even_spread_bps reads route.pool.fee, so the route has to
            # carry the corrected pool too. The engine does this already by
            # adopting the confirmed snapshot as route state; leaving it out
            # here would price the swap at the real fee and its cost at the
            # guessed one, which is a third number belonging to neither.
            route = replace(route, pool=pool_snapshot)
        except ValueError:
            pass

    pool = pool_snapshot.to_pool()
    reference = reference_price_usd(route, pool, bridge_price_usd)
    if reference <= 0:
        run.skip("no reference price")
        return None

    quantity = notional_usd / reference
    model_out = amount_out(pool, quantity, Side.SELL_BASE)
    breakeven = breakeven_spread_bps(route, config, notional_usd, 0.0, 0.0)

    observation = ShadowObservation(
        timestamp=time.time(),
        route_id=route.route_id,
        token=route.token_symbol,
        chain=pool_snapshot.chain_id,
        dex=pool_snapshot.dex_id,
        notional_usd=notional_usd,
        model_reference=reference,
        cex_bid=bid,
        cex_ask=ask,
        edge_bps=_edge_bps(reference, bid, ask),
        breakeven_bps=breakeven,
        model_out=model_out,
    )
    observation.pool_kind = ""

    base = pool_snapshot.base_address
    quote = pool_snapshot.quote_address
    if not base or not quote:
        observation.note = "pool has no token addresses"
        run.skip("no token addresses")
        return observation

    # Decimals come from the chain, not from a default. Assuming 18 would
    # misprice every 6- and 8-decimal token by a factor of 10^10 or more,
    # and the quoter would answer that without complaint -- a wrong number
    # rather than a refusal, which is the failure to avoid.
    if identity is None:
        observation.note = "pool identity unreadable, so decimals unknown"
        run.skip("identity unreadable")
        return observation
    observation.pool_kind = identity.kind
    if base.lower() == identity.token0.lower():
        decimals_in, decimals_out = identity.decimals0, identity.decimals1
    else:
        decimals_in, decimals_out = identity.decimals1, identity.decimals0

    amount_in_raw = int(quantity * 10**decimals_in)
    if amount_in_raw <= 0:
        observation.note = "size rounds to zero raw units"
        run.skip("size rounds to zero")
        return observation

    # The family decides which instrument can price this pool at all. A V2
    # router asked about a concentrated pool answers about a different pool
    # rather than declining, which is how a -4,032 bps "disagreement" got
    # recorded as a finding.
    quoted = await quote_exact_in(
        rpc,
        pool_snapshot.chain_id,
        pool_snapshot.dex_id,
        base,
        quote,
        amount_in_raw,
        decimals_in,
        decimals_out,
        model_out,
        kind=identity.kind,
        fee_bps=identity.fee_bps,
        stable=identity.stable,
        factory=identity.factory,
    )
    if quoted is None:
        observation.note = f"no quoter answered for a {identity.kind} pool"
        run.skip(f"{identity.kind}: not quotable")
        return observation

    observation.router_out = quoted.amount_out
    observation.disagreement_bps = quoted.disagreement_bps
    observation.quoted = True
    run.quoted += 1
    return observation


class ShadowRecorder:
    """Appends observations as they are made, flushed per write."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = None
        self.written = 0

    def __enter__(self) -> "ShadowRecorder":
        self._handle = self.path.open("a", encoding="utf-8")
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def write(self, observation: ShadowObservation) -> None:
        if self._handle is None:
            return
        try:
            self._handle.write(json.dumps(observation.as_dict(), default=str) + "\n")
            self._handle.flush()
            self.written += 1
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("could not record observation: %s", exc)
