"""Build the candidate universe from KuCoin's listings.

The universe is every KuCoin spot market that (a) settles in USDT, (b) is
actually trading, (c) carries enough volume to be worth quoting into, and
(d) corresponds to a token KuCoin can move on at least one chain that hosts
a DEX we can price.

Condition (d) is the binding one and is why the paper's framework needs
address-level identity: a listing whose deposits and withdrawals KuCoin does
not support on any DEX-bearing chain cannot be arbitraged at all, because
the inventory can never be rotated between venues (Eq. 9).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..config import CHAIN_ID_MAP, Config, STABLE_SYMBOLS
from ..core.costs import gas_for
from ..core.models import ChainToken, CexSymbol
from ..exchanges.kucoin import CurrencyChains

logger = logging.getLogger(__name__)

QUOTE_CURRENCY = "USDT"


@dataclass
class TokenCandidate:
    """A KuCoin-listed token with at least one usable on-chain address."""

    symbol: str
    cex_symbol: str
    market: CexSymbol
    chain_tokens: dict[str, ChainToken]
    """Keyed by DexScreener chain id."""

    @property
    def cex_price_usd(self) -> float:
        return self.market.mid_price

    def lookups(self) -> list[tuple[str, str]]:
        """``(chain_id, address)`` pairs to query for pools."""
        return [
            (chain, token.address)
            for chain, token in self.chain_tokens.items()
            if token.address
        ]


@dataclass
class Universe:
    """The discovered candidate set plus the reference data behind it."""

    candidates: dict[str, TokenCandidate]
    symbols: dict[str, CexSymbol]
    currencies: dict[str, CurrencyChains]
    bridge_prices: dict[str, float]
    stats: dict[str, int]

    def bridge_price_usd(self, symbol: str) -> float:
        """USD price of a bridge/quote asset, 1.0 for stablecoins."""
        upper = symbol.upper()
        if upper in STABLE_SYMBOLS:
            return 1.0
        return self.bridge_prices.get(upper, 0.0)


def map_chain(kucoin_chain_id: str) -> str | None:
    """Translate a KuCoin chain id to the DexScreener equivalent."""
    return CHAIN_ID_MAP.get((kucoin_chain_id or "").lower())


def build_universe(
    symbols: dict[str, CexSymbol],
    currencies: dict[str, CurrencyChains],
    config: Config,
) -> Universe:
    """Select tradeable tokens and resolve their on-chain addresses."""
    filters = config.filters
    allowed = {c.lower() for c in filters.allowed_chains}
    blocked = {c.lower() for c in filters.blocked_chains}

    stats = {
        "markets_total": len(symbols),
        "markets_usdt": 0,
        "rejected_disabled": 0,
        "rejected_low_volume": 0,
        "rejected_wide_spread": 0,
        "rejected_no_currency": 0,
        "rejected_no_contract": 0,
        "rejected_chain_unmapped": 0,
        "rejected_transfers_disabled": 0,
        "rejected_gas_too_high": 0,
        "rejected_no_chain": 0,
        "accepted": 0,
    }

    gas_ceiling = min(
        filters.max_gas_usd,
        config.capital.resolved_max_trade_usd() * filters.max_gas_fraction_of_trade,
    )

    candidates: dict[str, TokenCandidate] = {}
    for symbol, market in symbols.items():
        if market.quote != QUOTE_CURRENCY:
            continue
        stats["markets_usdt"] += 1

        if not market.enabled:
            stats["rejected_disabled"] += 1
            continue
        if market.volume_24h_usd < filters.min_cex_volume_24h_usd:
            stats["rejected_low_volume"] += 1
            continue
        if market.spread_bps > filters.max_cex_spread_bps:
            stats["rejected_wide_spread"] += 1
            continue

        currency = currencies.get(market.base)
        if currency is None:
            stats["rejected_no_currency"] += 1
            continue

        chain_tokens = _resolve_chains(
            currency,
            filters,
            allowed,
            blocked,
            gas_ceiling,
            config.fees.gas_overrides,
            stats,
        )
        if not chain_tokens:
            stats["rejected_no_chain"] += 1
            continue

        candidates[market.base] = TokenCandidate(
            symbol=market.base,
            cex_symbol=symbol,
            market=market,
            chain_tokens=chain_tokens,
        )
        stats["accepted"] += 1

    bridge_prices = _collect_bridge_prices(symbols)
    logger.info(
        "universe: %d candidates from %d USDT markets",
        stats["accepted"],
        stats["markets_usdt"],
    )
    return Universe(
        candidates=candidates,
        symbols=symbols,
        currencies=currencies,
        bridge_prices=bridge_prices,
        stats=stats,
    )


def _resolve_chains(
    currency: CurrencyChains,
    filters,
    allowed: set[str],
    blocked: set[str],
    gas_ceiling: float,
    gas_overrides: dict[str, float],
    stats: dict[str, int],
) -> dict[str, ChainToken]:
    """Map a currency's chains onto DexScreener chains, applying filters.

    Rejections are attributed to a specific cause rather than lumped
    together, because the causes mean very different things: a coin with no
    contract address is native to a chain that has no AMM we can price
    (Bitcoin, XRP), whereas a gas rejection is an economic judgement that
    depends on the configured capital and would reverse at a larger size.
    """
    resolved: dict[str, ChainToken] = {}
    for kucoin_chain, token in currency.tokens.items():
        if not token.address:
            stats["rejected_no_contract"] += 1
            continue
        chain_id = map_chain(kucoin_chain)
        if chain_id is None:
            stats["rejected_chain_unmapped"] += 1
            continue
        if chain_id in blocked:
            continue
        if allowed and chain_id not in allowed:
            continue
        if filters.require_withdrawable and not (
            token.withdrawal_enabled and token.deposit_enabled
        ):
            stats["rejected_transfers_disabled"] += 1
            continue
        if gas_for(chain_id, gas_overrides) > gas_ceiling:
            stats["rejected_gas_too_high"] += 1
            continue
        # Prefer the first mapping seen for a chain; KuCoin occasionally
        # lists two ids that resolve to the same network (e.g. ton/ton2).
        resolved.setdefault(chain_id, token)
    return resolved


def _collect_bridge_prices(symbols: dict[str, CexSymbol]) -> dict[str, float]:
    """USD prices for every currency with a USDT market.

    A triangular route values the DEX pool's quote asset with the same CEX
    market that later executes the balancing trade, so quote price and
    execution price come from one source and cannot drift apart.
    """
    prices: dict[str, float] = {}
    for market in symbols.values():
        if market.quote != QUOTE_CURRENCY or not market.enabled:
            continue
        price = market.mid_price
        if price > 0:
            prices[market.base.upper()] = price
    return prices
