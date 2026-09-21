"""Deterministic builders for test fixtures."""

from __future__ import annotations

import time

from arbsim.core.amm import AmmModel
from arbsim.core.models import CexSymbol, ChainToken, DexPool, Route, Strategy
from arbsim.core.orderbook import Level, OrderBook

DAY_MS = 86_400_000


def make_pool(
    base_symbol: str = "TKN",
    quote_symbol: str = "USDC",
    base_address: str = "0xbase",
    quote_address: str = "0xquote",
    price_native: float = 2.0,
    price_usd: float = 2.0,
    reserve_base: float = 500_000.0,
    reserve_quote: float | None = None,
    liquidity_usd: float = 2_000_000.0,
    volume_24h_usd: float = 500_000.0,
    chain_id: str = "base",
    dex_id: str = "uniswap",
    labels: tuple[str, ...] = ("v2",),
    fee: float = 0.003,
    age_days: float = 200.0,
    amm_model: AmmModel = AmmModel.CPMM,
    reserve_source: str = "reported",
    txns_24h: int = 500,
) -> DexPool:
    """Build a pool whose reserves price it at ``price_native`` by default.

    The real parser guarantees that invariant (see ``_reconcile_reserves``),
    so a factory that let the two disagree would produce fixtures no
    production code path can ever see. Passing ``reserve_quote`` explicitly
    opts out, which is how the deliberately inconsistent fixtures are built.
    """
    if reserve_quote is None:
        reserve_quote = reserve_base * price_native
    return DexPool(
        pair_address="0xpair",
        chain_id=chain_id,
        dex_id=dex_id,
        labels=labels,
        base_symbol=base_symbol,
        base_address=base_address,
        quote_symbol=quote_symbol,
        quote_address=quote_address,
        price_native=price_native,
        price_usd=price_usd,
        reserve_base=reserve_base,
        reserve_quote=reserve_quote,
        liquidity_usd=liquidity_usd,
        volume_24h_usd=volume_24h_usd,
        txns_24h=txns_24h,
        created_at_ms=int(time.time() * 1000 - age_days * DAY_MS),
        fee=fee,
        amm_model=amm_model,
        reserve_source=reserve_source,
    )


def make_symbol(
    symbol: str = "TKN-USDT",
    base: str = "TKN",
    quote: str = "USDT",
    last_price: float = 2.0,
    best_bid: float = 1.999,
    best_ask: float = 2.001,
    volume_24h_usd: float = 5_000_000.0,
    enabled: bool = True,
) -> CexSymbol:
    return CexSymbol(
        symbol=symbol,
        base=base,
        quote=quote,
        min_funds=0.1,
        base_min_size=0.01,
        price_increment=0.0001,
        base_increment=0.01,
        enabled=enabled,
        last_price=last_price,
        best_bid=best_bid,
        best_ask=best_ask,
        volume_24h_usd=volume_24h_usd,
    )


def make_chain_token(
    symbol: str = "TKN",
    chain_id: str = "base",
    address: str = "0xbase",
    withdrawal_fee: float = 0.5,
    withdrawal_enabled: bool = True,
    deposit_enabled: bool = True,
) -> ChainToken:
    return ChainToken(
        symbol=symbol,
        chain_id=chain_id,
        address=address,
        withdrawal_fee=withdrawal_fee,
        withdrawal_enabled=withdrawal_enabled,
        deposit_enabled=deposit_enabled,
    )


def make_route(
    strategy: Strategy = Strategy.TWO_POINT,
    pool: DexPool | None = None,
    token_symbol: str = "TKN",
    cex_symbol: str = "TKN-USDT",
    bridge_symbol: str = "",
    gas_usd: float = 0.02,
    needs_stable_conversion: bool = False,
) -> Route:
    return Route(
        token_symbol=token_symbol,
        strategy=strategy,
        pool=pool if pool is not None else make_pool(),
        cex_symbol=cex_symbol,
        bridge_symbol=bridge_symbol,
        needs_stable_conversion=needs_stable_conversion,
        chain_token=make_chain_token(symbol=token_symbol),
        gas_usd=gas_usd,
    )


def make_book(
    mid: float = 2.0,
    spread_bps: float = 10.0,
    levels: int = 20,
    size_per_level: float = 5_000.0,
    step_bps: float = 5.0,
    symbol: str = "TKN-USDT",
    sequence: int = 0,
) -> OrderBook:
    """A symmetric book with uniform depth around ``mid``."""
    half_spread = mid * spread_bps / 20_000.0
    step = mid * step_bps / 10_000.0
    bids = tuple(
        Level(mid - half_spread - index * step, size_per_level)
        for index in range(levels)
    )
    asks = tuple(
        Level(mid + half_spread + index * step, size_per_level)
        for index in range(levels)
    )
    return OrderBook(
        symbol=symbol,
        bids=bids,
        asks=asks,
        timestamp_ms=int(time.time() * 1000),
        sequence=sequence,
    )


def dexscreener_record(
    base_symbol: str = "TKN",
    quote_symbol: str = "WETH",
    base_address: str = "0xbase",
    quote_address: str = "0xquote",
    price_native: float = 0.001,
    price_usd: float = 3.0,
    reserve_base: float | None = None,
    reserve_quote: float | None = None,
    liquidity_usd: float = 1_000_000.0,
    labels: list[str] | None = None,
    dex_id: str = "uniswap",
    chain_id: str = "ethereum",
    volume_24h: float = 250_000.0,
    age_days: float = 100.0,
) -> dict:
    """A raw API record shaped exactly like DexScreener's response.

    When reserves are not given they are made consistent with the quoted
    price, which is what a genuine constant-product pool looks like.
    """
    if reserve_base is None:
        reserve_base = 100_000.0
    if reserve_quote is None:
        reserve_quote = reserve_base * price_native
    return {
        "chainId": chain_id,
        "dexId": dex_id,
        "pairAddress": "0xPAIR",
        "labels": labels if labels is not None else [],
        "baseToken": {"address": base_address, "symbol": base_symbol, "name": base_symbol},
        "quoteToken": {
            "address": quote_address,
            "symbol": quote_symbol,
            "name": quote_symbol,
        },
        "priceNative": str(price_native),
        "priceUsd": str(price_usd),
        "liquidity": {
            "usd": liquidity_usd,
            "base": reserve_base,
            "quote": reserve_quote,
        },
        "volume": {"h24": volume_24h},
        "txns": {"h24": {"buys": 100, "sells": 120}},
        "pairCreatedAt": int(time.time() * 1000 - age_days * DAY_MS),
    }
