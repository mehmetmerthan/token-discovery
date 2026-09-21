"""KuCoin public market-data client.

Only unauthenticated endpoints are used -- this system simulates, it never
places an order, so no API key, secret or passphrase is required and none is
read from the environment.

Three endpoints carry the work:

``/api/v1/symbols``
    the tradeable universe and each market's size/price increments;
``/api/v1/market/allTickers``
    one call for every market's top of book and 24h volume;
``/api/v1/market/orderbook/level2_100``
    full visible depth, which Eq. (4)/(5) are evaluated against;
``/api/v3/currencies``
    per-currency chain metadata -- crucially the **contract address** KuCoin
    credits on each chain, plus the withdrawal fee of Eq. (9).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from ..core.models import ChainToken, CexSymbol
from ..core.orderbook import OrderBook
from .http import HttpClient

logger = logging.getLogger(__name__)

BASE_URL = "https://api.kucoin.com"


@dataclass
class CurrencyChains:
    """A KuCoin currency and the chains it can be moved over."""

    currency: str
    name: str
    tokens: dict[str, ChainToken]
    """Keyed by KuCoin ``chainId``."""


class KuCoinClient:
    """Async client over KuCoin's public market-data REST API."""

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    async def fetch_symbols(self, use_cache: bool = True) -> dict[str, CexSymbol]:
        """All trading pairs, keyed by symbol (e.g. ``BTC-USDT``)."""
        payload = await self.http.get_json(
            f"{BASE_URL}/api/v1/symbols", use_cache=use_cache
        )
        symbols: dict[str, CexSymbol] = {}
        for row in payload.get("data", []):
            symbols[row["symbol"]] = CexSymbol(
                symbol=row["symbol"],
                base=row["baseCurrency"],
                quote=row["quoteCurrency"],
                min_funds=_to_float(row.get("minFunds")),
                base_min_size=_to_float(row.get("baseMinSize")),
                price_increment=_to_float(row.get("priceIncrement")),
                base_increment=_to_float(row.get("baseIncrement")),
                enabled=bool(row.get("enableTrading", False)),
            )
        logger.info("kucoin: %d symbols", len(symbols))
        return symbols

    async def fetch_tickers(self) -> dict[str, dict]:
        """Top of book and 24h stats for every market, in one request."""
        payload = await self.http.get_json(f"{BASE_URL}/api/v1/market/allTickers")
        data = payload.get("data") or {}
        return {row["symbol"]: row for row in data.get("ticker", [])}

    async def fetch_currencies(self, use_cache: bool = True) -> dict[str, CurrencyChains]:
        """Every currency with its per-chain contract address and fees.

        This is the identity backbone of the whole system: it maps a KuCoin
        ticker to the exact on-chain contract KuCoin itself settles, which is
        what makes address-based pool matching possible.
        """
        payload = await self.http.get_json(
            f"{BASE_URL}/api/v3/currencies", use_cache=use_cache
        )
        currencies: dict[str, CurrencyChains] = {}
        for row in payload.get("data", []):
            symbol = row.get("currency")
            if not symbol:
                continue
            tokens: dict[str, ChainToken] = {}
            for chain in row.get("chains") or []:
                address = (chain.get("contractAddress") or "").strip()
                chain_id = chain.get("chainId")
                if not chain_id:
                    continue
                tokens[chain_id] = ChainToken(
                    symbol=symbol,
                    chain_id=chain_id,
                    address=address,
                    withdrawal_fee=_to_float(chain.get("withdrawalMinFee")),
                    withdrawal_enabled=bool(chain.get("isWithdrawEnabled", False)),
                    deposit_enabled=bool(chain.get("isDepositEnabled", False)),
                    withdrawal_min=_to_float(chain.get("withdrawalMinSize")),
                )
            currencies[symbol] = CurrencyChains(
                currency=symbol,
                name=row.get("fullName") or symbol,
                tokens=tokens,
            )
        logger.info("kucoin: %d currencies", len(currencies))
        return currencies

    async def fetch_orderbook(self, symbol: str, depth: int = 100) -> OrderBook | None:
        """Level-2 snapshot for one market.

        ``depth`` selects the 20- or 100-level endpoint.  100 levels is
        strongly preferred: with only 20 levels a $1,000 market order in a
        thin altcoin market can exhaust the visible book, which the walker
        correctly reports as ``exhausted`` but which then discards a route
        that may in fact be tradeable.
        """
        endpoint = "level2_100" if depth > 20 else "level2_20"
        payload = await self.http.get_json_safe(
            f"{BASE_URL}/api/v1/market/orderbook/{endpoint}",
            params={"symbol": symbol},
        )
        if not payload or payload.get("code") != "200000":
            return None
        data = payload.get("data") or {}
        if not data.get("bids") or not data.get("asks"):
            return None
        return OrderBook.from_raw(
            symbol=symbol,
            bids=data.get("bids", []),
            asks=data.get("asks", []),
            timestamp_ms=int(data.get("time", 0)),
            # KuCoin sends the sequence as a digit string; absent reads as
            # 0, which the book treats as "unknown", never as "unchanged".
            sequence=_to_int(data.get("sequence")),
        )

    async def fetch_orderbooks(
        self, symbols: list[str], depth: int = 100
    ) -> dict[str, OrderBook]:
        """Fetch many order books concurrently, dropping failures."""
        if not symbols:
            return {}
        results = await asyncio.gather(
            *(self.fetch_orderbook(symbol, depth) for symbol in symbols),
            return_exceptions=True,
        )
        books: dict[str, OrderBook] = {}
        for symbol, result in zip(symbols, results):
            if isinstance(result, OrderBook) and result.is_valid:
                books[symbol] = result
            elif isinstance(result, BaseException):
                logger.debug("orderbook fetch failed for %s: %s", symbol, result)
        return books


def apply_tickers(
    symbols: dict[str, CexSymbol], tickers: dict[str, dict]
) -> dict[str, CexSymbol]:
    """Fold ticker data into the symbol table, returning a new mapping.

    ``volValue`` is KuCoin's 24h turnover in the quote currency, so for a
    ``-USDT`` market it is already a USD figure.
    """
    updated: dict[str, CexSymbol] = {}
    for symbol, meta in symbols.items():
        ticker = tickers.get(symbol)
        if ticker is None:
            updated[symbol] = meta
            continue
        fees = fees_from_ticker(ticker)
        maker_fee, taker_fee = fees if fees is not None else (0.0, 0.0)
        updated[symbol] = CexSymbol(
            symbol=meta.symbol,
            base=meta.base,
            quote=meta.quote,
            min_funds=meta.min_funds,
            base_min_size=meta.base_min_size,
            price_increment=meta.price_increment,
            base_increment=meta.base_increment,
            enabled=meta.enabled,
            last_price=_to_float(ticker.get("last")),
            best_bid=_to_float(ticker.get("buy")),
            best_ask=_to_float(ticker.get("sell")),
            volume_24h_usd=_to_float(ticker.get("volValue")),
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            fee_source="venue" if fees is not None else "assumed",
        )
    return updated


def fees_from_ticker(ticker: dict) -> tuple[float, float] | None:
    """The market's ``(maker, taker)`` fee as fractions, before discounts.

    KuCoin's ticker carries ``makerFeeRate``/``takerFeeRate`` -- the class-A
    base, 0.001 -- and ``makerCoefficient``/``takerCoefficient``, 1, 2 or 3.
    The fee charged is their product. Read on 2026-09-21: AKE, HANA, DEUS
    and RAIN are coefficient 3, COQ and UB coefficient 2, and the flat 0.1%
    the simulator assumed for all of them was the class-A figure. Every
    number in a run rests on a leg fee, and this one was published in a
    response the engine already fetched every six seconds.

    Returns ``None`` when the feed omits the rate, so a missing field reads
    as "unknown" rather than as "free".
    """
    maker_rate = _to_float(ticker.get("makerFeeRate"))
    taker_rate = _to_float(ticker.get("takerFeeRate"))
    if maker_rate <= 0 or taker_rate <= 0:
        return None
    maker_coefficient = _to_float(ticker.get("makerCoefficient")) or 1.0
    taker_coefficient = _to_float(ticker.get("takerCoefficient")) or 1.0
    return maker_rate * maker_coefficient, taker_rate * taker_coefficient


def _to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _to_int(value: object) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0
