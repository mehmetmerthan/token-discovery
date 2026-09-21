"""Pool orientation, identity checks and selection filters."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..config import Config
from ..core.models import DexPool

logger = logging.getLogger(__name__)


def orient_to_token(pool: DexPool, token_address: str) -> DexPool | None:
    """Return ``pool`` with ``token_address`` as the base token.

    A pool record names one token base and the other quote by the feed's own
    convention, which has nothing to do with which token we are arbitraging.
    When our token sits on the quote side the record is inverted: reserves
    swap, the native price becomes its reciprocal, and the USD price of the
    new base is recovered as ``price_usd / price_native`` -- the old quote
    token's USD price.

    Returns ``None`` if the pool does not contain the token at all.
    """
    target = token_address.lower()
    if pool.base_address.lower() == target:
        return pool
    if pool.quote_address.lower() != target:
        return None
    if pool.price_native <= 0:
        return None

    return DexPool(
        pair_address=pool.pair_address,
        chain_id=pool.chain_id,
        dex_id=pool.dex_id,
        labels=pool.labels,
        base_symbol=pool.quote_symbol,
        base_address=pool.quote_address,
        quote_symbol=pool.base_symbol,
        quote_address=pool.base_address,
        price_native=1.0 / pool.price_native,
        price_usd=pool.price_usd / pool.price_native,
        reserve_base=pool.reserve_quote,
        reserve_quote=pool.reserve_base,
        liquidity_usd=pool.liquidity_usd,
        volume_24h_usd=pool.volume_24h_usd,
        txns_24h=pool.txns_24h,
        created_at_ms=pool.created_at_ms,
        fee=pool.fee,
        amm_model=pool.amm_model,
        concentration=pool.concentration,
        # Inverting the pair changes nothing about where its reserves came
        # from or whether its fee was declared. Dropping these relabelled a
        # synthetic-depth pool reached from its quote side as "reported".
        reserve_source=pool.reserve_source,
        reserve_error=pool.reserve_error,
        fee_source=pool.fee_source,
        fetched_at=pool.fetched_at,
    )


@dataclass
class PoolRejection:
    """Why a pool was discarded, retained for the discovery report."""

    pool_id: str
    token: str
    reason: str
    detail: str = ""


class PoolFilter:
    """Applies the Section 4 selection criteria to candidate pools.

    The paper's criteria, in order of how often they bind in practice:

    * **sufficient TVL** -- deeper reserves permit larger arbitrage volume at
      a given slippage budget;
    * **live but not frantic flow** -- a pool with no volume cannot be
      exited; a pool with extreme turnover is aggregator-routed and
      continuously re-priced, so deviations never persist long enough to
      capture;
    * **price agreement with the CEX** -- a large gap signals a different
      asset, a stale feed, or reserves too thin for the quote to be real;
    * **tractable pricing** -- a concentrated-liquidity pool is priced with
      its total balances, which understates depth, so it is admitted only
      when the configuration says so and is flagged either way;
    * **cheap enough gas** -- fixed per-swap cost must leave room for profit
      at the trade sizes this capital base allows.
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self.filters = config.filters
        self.rejections: list[PoolRejection] = []
        self.counts: dict[str, int] = {}

    def _reject(self, pool: DexPool, token: str, reason: str, detail: str = "") -> None:
        self.counts[reason] = self.counts.get(reason, 0) + 1
        if len(self.rejections) < 2_000:
            self.rejections.append(
                PoolRejection(
                    pool_id=pool.identifier, token=token, reason=reason, detail=detail
                )
            )

    def accept(self, pool: DexPool, token: str, cex_price_usd: float) -> bool:
        """True when ``pool`` passes every selection criterion."""
        filters = self.filters

        if pool.liquidity_usd < filters.min_pool_liquidity_usd:
            self._reject(
                pool, token, "low_liquidity", f"${pool.liquidity_usd:,.0f}"
            )
            return False

        if pool.volume_24h_usd < filters.min_pool_volume_24h_usd:
            self._reject(pool, token, "low_volume", f"${pool.volume_24h_usd:,.0f}")
            return False

        if pool.turnover > filters.max_pool_turnover:
            self._reject(pool, token, "high_turnover", f"{pool.turnover:.1f}x")
            return False

        if pool.age_days < filters.min_pool_age_days:
            self._reject(pool, token, "too_new", f"{pool.age_days:.1f}d")
            return False

        if pool.is_concentrated and not filters.include_concentrated:
            self._reject(pool, token, "concentrated_excluded", pool.version_label)
            return False

        if cex_price_usd > 0 and pool.price_usd > 0:
            divergence = abs(pool.price_usd / cex_price_usd - 1.0)
            if divergence > filters.max_price_divergence:
                self._reject(
                    pool, token, "price_divergence", f"{divergence * 100:.1f}%"
                )
                return False
        elif pool.price_usd <= 0:
            self._reject(pool, token, "no_price", "")
            return False

        # Post-reconciliation the reserve ratio must reproduce the quoted
        # price; if it does not, the record is internally inconsistent and
        # every downstream slippage number derived from it would be fiction.
        implied = pool.reserve_quote / pool.reserve_base if pool.reserve_base else 0.0
        if implied <= 0 or pool.price_native <= 0:
            self._reject(pool, token, "bad_reserves", "")
            return False
        if abs(implied / pool.price_native - 1.0) > 0.02:
            self._reject(pool, token, "unreconciled_reserves", "")
            return False

        self.counts["accepted"] = self.counts.get("accepted", 0) + 1
        if pool.reserve_source == "synthetic":
            self.counts["accepted_synthetic_depth"] = (
                self.counts.get("accepted_synthetic_depth", 0) + 1
            )
        return True

    def summary(self) -> dict[str, int]:
        return dict(sorted(self.counts.items(), key=lambda kv: -kv[1]))


def rank_pools(pools: list[DexPool], limit: int) -> list[DexPool]:
    """Keep the ``limit`` most tradeable pools for a token.

    Ranked by depth, since depth is what bounds achievable trade size at a
    fixed slippage budget, with a tie-break toward constant-product pools
    whose reserves price exactly rather than approximately.
    """
    return sorted(
        pools,
        key=lambda pool: (pool.liquidity_usd, not pool.is_concentrated),
        reverse=True,
    )[:limit]
