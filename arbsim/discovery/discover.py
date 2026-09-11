"""Discovery orchestration: KuCoin listings in, arbitrage routes out."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from ..config import Config, STABLE_SYMBOLS
from ..core.models import DexPool, Route
from ..exchanges.dexscreener import DexScreenerClient
from ..exchanges.kucoin import KuCoinClient, apply_tickers
from .pools import PoolFilter, orient_to_token, rank_pools
from .routes import build_routes, deduplicate_routes
from .universe import Universe, build_universe

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryResult:
    """Routes found, plus the funnel that produced them."""

    routes: list[Route]
    universe: Universe
    pool_stats: dict[str, int] = field(default_factory=dict)
    route_stats: dict[str, int] = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    pools_seen: int = 0
    tokens_with_pools: int = 0

    @property
    def tokens(self) -> list[str]:
        return sorted({route.token_symbol for route in self.routes})

    def funnel(self) -> dict:
        """The discovery funnel, for the report header."""
        two_point = sum(1 for r in self.routes if r.strategy.value == "two_point")
        stats = self.universe.stats
        return {
            "markets_total": stats.get("markets_total", 0),
            "markets_usdt": stats.get("markets_usdt", 0),
            "dropped_low_cex_volume": stats.get("rejected_low_volume", 0),
            "dropped_no_onchain_contract": stats.get("rejected_no_chain", 0),
            "token_candidates": stats.get("accepted", 0),
            "tokens_with_pools": self.tokens_with_pools,
            "pools_seen": self.pools_seen,
            "pools_accepted": self.pool_stats.get("accepted", 0),
            "routes": len(self.routes),
            "routes_two_point": two_point,
            "routes_triangular": len(self.routes) - two_point,
            "tokens_routed": len(self.tokens),
            "elapsed_seconds": round(self.elapsed_seconds, 1),
        }


class DiscoveryPipeline:
    """Resolves KuCoin listings to on-chain pools and builds routes."""

    def __init__(
        self,
        kucoin: KuCoinClient,
        dexscreener: DexScreenerClient,
        config: Config,
    ) -> None:
        self.kucoin = kucoin
        self.dexscreener = dexscreener
        self.config = config

    async def run(self) -> DiscoveryResult:
        started = time.monotonic()

        symbols, tickers, currencies = await asyncio.gather(
            self.kucoin.fetch_symbols(),
            self.kucoin.fetch_tickers(),
            self.kucoin.fetch_currencies(),
        )
        symbols = apply_tickers(symbols, tickers)
        universe = build_universe(symbols, currencies, self.config)

        lookups: list[tuple[str, str]] = []
        lookup_owner: dict[tuple[str, str], str] = {}
        for token_symbol, candidate in universe.candidates.items():
            for chain_id, address in candidate.lookups():
                key = (chain_id, address)
                if key not in lookup_owner:
                    lookup_owner[key] = token_symbol
                    lookups.append(key)

        logger.info(
            "fetching pools for %d token/chain pairs across %d tokens",
            len(lookups),
            len(universe.candidates),
        )
        pools_by_lookup = await self.dexscreener.fetch_token_pools_many(lookups)

        pool_filter = PoolFilter(self.config)
        route_stats: dict[str, int] = {}
        all_routes: list[Route] = []
        pools_seen = 0
        tokens_with_pools = 0

        listed_addresses = _listed_addresses(universe)

        for token_symbol, candidate in universe.candidates.items():
            token_is_stable = token_symbol.upper() in STABLE_SYMBOLS
            accepted: list[DexPool] = []
            for chain_id, address in candidate.lookups():
                if lookup_owner.get((chain_id, address)) != token_symbol:
                    # Two listings share one contract; the first owner keeps
                    # the pools so the same pool is not attributed twice.
                    continue
                raw_pools = pools_by_lookup.get((chain_id, address)) or []
                pools_seen += len(raw_pools)
                for pool in raw_pools:
                    oriented = orient_to_token(pool, address)
                    if oriented is None or oriented.chain_id != chain_id:
                        continue
                    if token_is_stable and _counterparty_is_listed(
                        oriented, listed_addresses
                    ):
                        # A stablecoin-base orientation turns what is really
                        # a two-point route for the volatile token into an
                        # awkward triangular one. Let the other token, which
                        # is also listed, claim this pool instead.
                        continue
                    if pool_filter.accept(
                        oriented, token_symbol, candidate.cex_price_usd
                    ):
                        accepted.append(oriented)

            if not accepted:
                continue
            tokens_with_pools += 1

            ranked = rank_pools(accepted, self.config.filters.max_pools_per_token)
            routes, counts = build_routes(candidate, ranked, universe, self.config)
            for reason, count in counts.items():
                route_stats[reason] = route_stats.get(reason, 0) + count
            all_routes.extend(routes)

        routes = deduplicate_routes(all_routes, self.config.filters.max_routes)

        result = DiscoveryResult(
            routes=routes,
            universe=universe,
            pool_stats=pool_filter.summary(),
            route_stats=route_stats,
            elapsed_seconds=time.monotonic() - started,
            pools_seen=pools_seen,
            tokens_with_pools=tokens_with_pools,
        )
        logger.info(
            "discovery complete: %d routes over %d tokens in %.1fs",
            len(routes),
            len(result.tokens),
            result.elapsed_seconds,
        )
        return result


def _listed_addresses(universe: Universe) -> set[str]:
    """Every ``chain:address`` that corresponds to a KuCoin-listed token."""
    addresses: set[str] = set()
    for candidate in universe.candidates.values():
        for chain_id, address in candidate.lookups():
            addresses.add(f"{chain_id}:{address.lower()}")
    return addresses


def _counterparty_is_listed(pool: DexPool, listed: set[str]) -> bool:
    """True when the pool's quote token is itself a KuCoin-listed token."""
    return f"{pool.chain_id}:{pool.quote_address.lower()}" in listed
