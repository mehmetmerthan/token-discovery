"""DexScreener client: pool discovery and live reserve snapshots.

Two endpoints are used, both public and unauthenticated:

``/token-pairs/v1/{chainId}/{tokenAddress}``
    every pool that trades a given token on a given chain.  Querying by
    *address* rather than by ticker is what makes the CEX/DEX match exact.

``/latest/dex/pairs/{chainId}/{pairAddresses}``
    a live refresh of up to 30 pools per call, used during simulation to
    re-read reserves each monitoring cycle.

The critical fields are ``liquidity.base`` and ``liquidity.quote``: the token
balances held by the pool.  Those are the ``r1``/``r2`` of Eq. (1), so the
conservation function can be evaluated directly rather than inferred from a
USD TVL figure.

Reserves are a block-confirmed view.  The paper's Section 2.3 point stands:
transactions sitting in the mempool have already changed the price a swap
would actually receive, and their ordering is not knowable in advance.  A
public REST feed cannot see them, so simulated DEX fills here are quoted
against confirmed state; :mod:`arbsim.sim.execution` models the residual as
explicit drift rather than pretending it is zero.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

from ..core.amm import AmmModel
from ..core.costs import dex_fee_for
from ..core.models import DexPool
from .http import HttpClient

logger = logging.getLogger(__name__)

BASE_URL = "https://api.dexscreener.com"
MAX_PAIRS_PER_REQUEST = 30


class DexScreenerClient:
    """Async client over DexScreener's public API."""

    def __init__(
        self,
        http: HttpClient,
        fee_overrides: dict[str, float] | None = None,
        concentration_factor: float = 1.0,
    ) -> None:
        self.http = http
        self.fee_overrides = {
            key.lower(): value for key, value in (fee_overrides or {}).items()
        }
        self.concentration_factor = concentration_factor

    async def fetch_token_pools(
        self, chain_id: str, token_address: str
    ) -> list[DexPool]:
        """All pools trading ``token_address`` on ``chain_id``."""
        url = f"{BASE_URL}/token-pairs/v1/{chain_id}/{token_address}"
        payload = await self.http.get_json_safe(url, default=[])
        if not isinstance(payload, list):
            return []
        pools = []
        for row in payload:
            pool = self._parse_pair(row)
            if pool is not None:
                pools.append(pool)
        return pools

    async def fetch_token_pools_many(
        self, requests: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], list[DexPool]]:
        """Fan out :meth:`fetch_token_pools` over ``(chain, address)`` pairs."""
        request_list = list(requests)
        if not request_list:
            return {}
        results = await asyncio.gather(
            *(
                self.fetch_token_pools(chain_id, address)
                for chain_id, address in request_list
            ),
            return_exceptions=True,
        )
        output: dict[tuple[str, str], list[DexPool]] = {}
        for key, result in zip(request_list, results):
            if isinstance(result, BaseException):
                logger.debug("pool fetch failed for %s: %s", key, result)
                output[key] = []
            else:
                output[key] = result
        return output

    async def refresh_pairs(
        self, chain_id: str, pair_addresses: list[str]
    ) -> dict[str, DexPool]:
        """Re-read live state for pools on one chain, batched 30 at a time."""
        refreshed: dict[str, DexPool] = {}
        for start in range(0, len(pair_addresses), MAX_PAIRS_PER_REQUEST):
            batch = pair_addresses[start : start + MAX_PAIRS_PER_REQUEST]
            url = f"{BASE_URL}/latest/dex/pairs/{chain_id}/{','.join(batch)}"
            payload = await self.http.get_json_safe(url, default=None)
            if not payload:
                continue
            rows = payload.get("pairs") or payload.get("pair") or []
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                pool = self._parse_pair(row)
                if pool is not None:
                    refreshed[pool.pair_address.lower()] = pool
        return refreshed

    async def refresh_pools(self, pools: list[DexPool]) -> dict[str, DexPool]:
        """Refresh a heterogeneous list of pools, grouping by chain."""
        by_chain: dict[str, list[str]] = {}
        for pool in pools:
            by_chain.setdefault(pool.chain_id, []).append(pool.pair_address)
        results = await asyncio.gather(
            *(
                self.refresh_pairs(chain_id, addresses)
                for chain_id, addresses in by_chain.items()
            ),
            return_exceptions=True,
        )
        merged: dict[str, DexPool] = {}
        for result in results:
            if isinstance(result, dict):
                merged.update(result)
        return merged

    def _parse_pair(self, row: dict[str, Any]) -> DexPool | None:
        """Convert one API record into a :class:`DexPool`.

        Records without usable reserves are dropped: without ``r1``/``r2``
        the conservation function cannot be evaluated, so no honest slippage
        estimate is possible and the pool is unusable regardless of its
        advertised TVL.
        """
        try:
            liquidity = row.get("liquidity") or {}
            reserve_base = _to_float(liquidity.get("base"))
            reserve_quote = _to_float(liquidity.get("quote"))
            if reserve_base <= 0 or reserve_quote <= 0:
                return None

            base_token = row.get("baseToken") or {}
            quote_token = row.get("quoteToken") or {}
            if not base_token.get("address") or not quote_token.get("address"):
                return None

            labels = tuple(str(label) for label in (row.get("labels") or []))
            dex_id = (row.get("dexId") or "").lower()
            chain_id = (row.get("chainId") or "").lower()

            fee = self._fee_for(dex_id, labels)

            price_native = _to_float(row.get("priceNative"))
            price_usd = _to_float(row.get("priceUsd"))
            liquidity_usd = _to_float(liquidity.get("usd"))
            reconciled = _reconcile_reserves(
                reserve_base=reserve_base,
                reserve_quote=reserve_quote,
                price_native=price_native,
                price_usd=price_usd,
                liquidity_usd=liquidity_usd,
                labels=labels,
                concentration_factor=self.concentration_factor,
            )
            if reconciled is None:
                return None
            reserve_base, reserve_quote, model, concentration, source, error = (
                reconciled
            )

            volume = row.get("volume") or {}
            txns = (row.get("txns") or {}).get("h24") or {}

            return DexPool(
                pair_address=row.get("pairAddress") or "",
                chain_id=chain_id,
                dex_id=dex_id,
                labels=labels,
                base_symbol=(base_token.get("symbol") or "").upper(),
                base_address=base_token.get("address") or "",
                quote_symbol=(quote_token.get("symbol") or "").upper(),
                quote_address=quote_token.get("address") or "",
                price_native=price_native,
                price_usd=price_usd,
                reserve_base=reserve_base,
                reserve_quote=reserve_quote,
                liquidity_usd=liquidity_usd,
                volume_24h_usd=_to_float(volume.get("h24")),
                txns_24h=int(_to_float(txns.get("buys")) + _to_float(txns.get("sells"))),
                created_at_ms=int(_to_float(row.get("pairCreatedAt"))),
                fee=fee,
                amm_model=model,
                concentration=concentration,
                reserve_source=source,
                reserve_error=error,
            )
        except (TypeError, ValueError, AttributeError) as exc:
            logger.debug("failed to parse pair record: %s", exc)
            return None

    def _fee_for(self, dex_id: str, labels: tuple[str, ...]) -> float:
        for label in labels:
            key = f"{dex_id}:{label.lower()}"
            if key in self.fee_overrides:
                return self.fee_overrides[key]
        if dex_id in self.fee_overrides:
            return self.fee_overrides[dex_id]
        return dex_fee_for(dex_id, list(labels))


CPMM_TOLERANCE = 0.015
"""How far the reserve ratio may sit from the quoted price and still be
treated as a genuine constant-product pool.  Observed error for real V2
pools is under 0.01%; for concentrated pools it runs to tens of percent."""


def _reconcile_reserves(
    reserve_base: float,
    reserve_quote: float,
    price_native: float,
    price_usd: float,
    liquidity_usd: float,
    labels: tuple[str, ...],
    concentration_factor: float,
) -> tuple[float, float, AmmModel, float, str, float] | None:
    """Make reserves consistent with the pool's quoted price.

    For a constant-product pool the reserve ratio *is* the price, so the two
    agree and the reported balances can be used directly.  For a
    concentrated-liquidity pool the feed reports the pool's *total* token
    balances, which are spread across tick ranges and do not equal the spot
    price -- observed disagreement runs to 20-55%.

    Two consequences follow, and both matter:

    1. The quoted price, not the reserve ratio, is the pool's real price.
       Deriving price from mismatched reserves would manufacture enormous
       phantom arbitrage against the CEX.
    2. Depth must come from somewhere else.  Balanced reserves are
       synthesised from the pool's TVL at the true price, which reproduces
       the price exactly and models depth as if the liquidity were spread
       over ``[0, inf]``.  Real concentrated liquidity is deeper than that
       near spot, so the estimate errs toward too much slippage.

    Version labels are deliberately *not* used to make this call: the feed
    leaves ``labels`` empty for many concentrated pools, so classifying on
    labels alone silently applies constant-product maths to pools that do
    not obey it.  The data decides instead, and labels only break ties.

    Returns ``(reserve_base, reserve_quote, model, concentration, source,
    error)`` or ``None`` when the record cannot be priced at all.
    """
    if price_native <= 0 or price_usd <= 0:
        return None

    implied_price = reserve_quote / reserve_base
    error = abs(implied_price / price_native - 1.0)
    labelled_concentrated = bool(
        {label.lower() for label in labels} & {"v3", "v4", "clmm", "dlmm"}
    )

    if error <= CPMM_TOLERANCE and not labelled_concentrated:
        return reserve_base, reserve_quote, AmmModel.CPMM, 1.0, "reported", error

    if liquidity_usd <= 0:
        return None

    # Balanced synthetic pool: half the TVL on each side, at the true price.
    half_value_usd = liquidity_usd / 2.0
    synthetic_base = half_value_usd / price_usd
    synthetic_quote = half_value_usd * price_native / price_usd
    if synthetic_base <= 0 or synthetic_quote <= 0:
        return None
    return (
        synthetic_base,
        synthetic_quote,
        AmmModel.CONCENTRATED,
        concentration_factor,
        "synthetic",
        error,
    )


def _to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
