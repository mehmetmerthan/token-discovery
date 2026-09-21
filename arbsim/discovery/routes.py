"""Route construction: binding a DEX pool to its balancing CEX leg(s).

Section 3.2 of the paper distinguishes two topologies, and which one applies
is decided entirely by the pool's quote token:

*Two-point* -- the pool is quoted in a dollar stablecoin, so a single CEX
limit order in ``TOKEN-USDT`` balances the swap.  Cheaper (two trades, one
taker fee avoided) and the strategy the paper deploys on SEI.

*Triangular* -- the pool is quoted in a volatile asset such as WETH or SOL
and no CEX lists that exact pair, so the pool's pair is reconstructed from
``TOKEN-USDT`` and ``QUOTE-USDT``.  This is the DFI-SOL construction: sell
DFI for SOL on-chain, then sell SOL for USDT on the CEX to return to the
starting currency.  It costs one extra taker fee plus order book slippage
(Eq. 7), but the paper argues it faces less competition precisely because it
is harder to run.
"""

from __future__ import annotations

import logging

from ..config import Config, STABLE_SYMBOLS, WRAPPED_NATIVE_MAP
from ..core.costs import gas_for
from ..core.models import CexSymbol, ChainToken, DexPool, Route, Strategy
from .universe import QUOTE_CURRENCY, TokenCandidate, Universe, map_chain

logger = logging.getLogger(__name__)


def normalise_quote_symbol(symbol: str) -> str:
    """Map a wrapped native to the ticker the CEX lists it under."""
    upper = (symbol or "").upper()
    return WRAPPED_NATIVE_MAP.get(upper, upper)


def build_routes(
    candidate: TokenCandidate,
    pools: list[DexPool],
    universe: Universe,
    config: Config,
) -> tuple[list[Route], dict[str, int]]:
    """Construct every viable route for one token, with rejection counts."""
    strategy_config = config.strategy
    routes: list[Route] = []
    counts: dict[str, int] = {}

    def reject(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for pool in pools:
        quote_symbol = normalise_quote_symbol(pool.quote_symbol)
        chain_token = candidate.chain_tokens.get(pool.chain_id)
        gas_usd = gas_for(pool.chain_id, config.fees.gas_overrides)

        if quote_symbol in STABLE_SYMBOLS:
            if not strategy_config.enable_two_point:
                reject("two_point_disabled")
                continue
            route = Route(
                token_symbol=candidate.symbol,
                strategy=Strategy.TWO_POINT,
                pool=pool,
                cex_symbol=candidate.cex_symbol,
                bridge_symbol="",
                needs_stable_conversion=quote_symbol != QUOTE_CURRENCY,
                chain_token=chain_token,
                gas_usd=gas_usd,
                cex_volume_24h_usd=candidate.market.volume_24h_usd,
                notes=_notes(pool, quote_symbol),
                quote_chain_token=_quote_chain_token(quote_symbol, pool.chain_id, universe),
            )
            route.adopt_cex_fees(_market_fees(candidate.market), None)
            routes.append(route)
            continue

        if not strategy_config.enable_triangular:
            reject("triangular_disabled")
            continue

        bridge_market = _bridge_market(quote_symbol, universe.symbols)
        if bridge_market is None:
            reject("bridge_not_listed")
            continue
        if universe.bridge_price_usd(quote_symbol) <= 0:
            reject("bridge_no_price")
            continue

        route = Route(
            token_symbol=candidate.symbol,
            strategy=Strategy.TRIANGULAR,
            pool=pool,
            cex_symbol=candidate.cex_symbol,
            bridge_symbol=bridge_market.symbol,
            needs_stable_conversion=False,
            chain_token=chain_token,
            gas_usd=gas_usd,
            cex_volume_24h_usd=candidate.market.volume_24h_usd,
            notes=_notes(pool, quote_symbol),
            quote_chain_token=_quote_chain_token(quote_symbol, pool.chain_id, universe),
        )
        route.adopt_cex_fees(
            _market_fees(candidate.market), _market_fees(bridge_market)
        )
        routes.append(route)

    return routes, counts


def _quote_chain_token(
    quote_symbol: str, chain_id: str, universe: Universe
) -> ChainToken | None:
    """How KuCoin moves the pool's quote asset on the pool's chain, if it does."""
    currencies = getattr(universe, "currencies", None) or {}
    currency = currencies.get(quote_symbol)
    if currency is None:
        return None
    for kucoin_chain, token in currency.tokens.items():
        if map_chain(kucoin_chain) == chain_id:
            return token
    return None


def _market_fees(market: CexSymbol) -> tuple[float, float] | None:
    """The fees a market published, or None when the feed said nothing."""
    if market.maker_fee > 0 and market.taker_fee > 0:
        return market.maker_fee, market.taker_fee
    return None


def _bridge_market(
    quote_symbol: str, symbols: dict[str, CexSymbol]
) -> CexSymbol | None:
    """Find the ``QUOTE-USDT`` market that closes a triangular cycle."""
    market = symbols.get(f"{quote_symbol}-{QUOTE_CURRENCY}")
    if market is None or not market.enabled or market.mid_price <= 0:
        return None
    return market


def _notes(pool: DexPool, quote_symbol: str) -> tuple[str, ...]:
    """Caveats worth surfacing next to a route's result."""
    notes: list[str] = []
    if pool.is_concentrated:
        notes.append(
            "concentrated-liquidity pool priced from total balances; "
            "depth understated, slippage conservative"
        )
    if quote_symbol != pool.quote_symbol.upper():
        notes.append(f"quote {pool.quote_symbol} mapped to {quote_symbol}")
    return tuple(notes)


def deduplicate_routes(routes: list[Route], limit: int) -> list[Route]:
    """Drop duplicate pools and cap the route count.

    The same pool can be reached from either of its two tokens; keeping both
    orientations would double-count the identical opportunity.  Ranking is by
    pool depth, which is the binding constraint on trade size.
    """
    seen: set[str] = set()
    unique: list[Route] = []
    for route in sorted(
        routes, key=lambda route: route.pool.liquidity_usd, reverse=True
    ):
        key = f"{route.pool.chain_id}:{route.pool.pair_address.lower()}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(route)
    if len(unique) > limit:
        logger.info("capping %d routes at %d", len(unique), limit)
    return unique[:limit]
