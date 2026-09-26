"""Offline fakes for driving arbsim.sim.engine.SimulationEngine tick by tick.

No network: the KuCoin client, the DexScreener client and the EVM RPC client are replaced by
in-memory objects whose answers the test sets per tick. Nothing here can sign or send anything.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.config import Config  # noqa: E402
from arbsim.core.models import Route, Strategy  # noqa: E402
from arbsim.core.orderbook import Level, OrderBook  # noqa: E402
from arbsim.exchanges.evm_rpc import ChainPrice  # noqa: E402
from tests.factories import make_chain_token, make_pool  # noqa: E402


class FakeKucoin:
    def __init__(self) -> None:
        self.tickers: dict[str, dict] = {}
        self.books: dict[str, OrderBook] = {}
        self.book_requests: list[list[str]] = []

    async def fetch_tickers(self) -> dict[str, dict]:
        return dict(self.tickers)

    async def fetch_orderbooks(self, symbols, depth=100):
        self.book_requests.append(list(symbols))
        return {s: self.books[s] for s in symbols if s in self.books}


class FakeDex:
    async def refresh_pools(self, pools):
        return {}


class FakeRpc:
    """read_prices answers from ``self.prices`` (chain:address -> ChainPrice or an Exception)."""

    def __init__(self) -> None:
        self.prices: dict[str, object] = {}
        self.fail_next: set[str] = set()
        self.request_count = 0
        self.failure_count = 0

    def supports(self, chain: str) -> bool:
        return True

    async def read_prices(self, requests, block_tag="latest"):
        out = {}
        for chain, address, _base, _quote in requests:
            key = f"{chain}:{address.lower()}"
            self.request_count += 1
            if key in self.fail_next:  # a transient failure: read_prices drops it, as the real one does
                self.fail_next.discard(key)
                self.failure_count += 1
                continue
            value = self.prices.get(key)
            if isinstance(value, ChainPrice):
                out[key] = value
        return out


def book(symbol: str, bid: float, ask: float, size: float, sequence: int, levels: int = 5) -> OrderBook:
    step = 0.0005
    return OrderBook(
        symbol=symbol,
        bids=tuple(Level(bid * (1 - step * i), size) for i in range(levels)),
        asks=tuple(Level(ask * (1 + step * i), size) for i in range(levels)),
        timestamp_ms=int(time.time() * 1000),
        sequence=sequence,
    )


def two_point_route(index: int, price: float = 2.0, fee: float = 0.0005) -> Route:
    symbol = f"T{index:02d}"
    pool = make_pool(
        base_symbol=symbol,
        base_address=f"0xbase{index:02d}",
        quote_symbol="USDT",
        quote_address="0xusdt",
        price_native=price,
        price_usd=price,
        reserve_base=5_000_000.0,
        liquidity_usd=20_000_000.0,
        volume_24h_usd=5_000_000.0,
        chain_id="bsc",
        dex_id="pancakeswap",
        fee=fee,
    )
    pool.pair_address = f"0xpair{index:02d}"
    return Route(
        token_symbol=symbol,
        strategy=Strategy.TWO_POINT,
        pool=pool,
        cex_symbol=f"{symbol}-USDT",
        chain_token=make_chain_token(symbol=symbol, chain_id="bsc", address=f"0xbase{index:02d}"),
        gas_usd=0.006,
        cex_volume_24h_usd=50_000_000.0,
    )


def chain_price(route: Route, price_native: float) -> ChainPrice:
    return ChainPrice(
        chain=route.pool.chain_id,
        address=route.pool.pair_address,
        kind="v2",
        price_native=price_native,
        reserve_base=5_000_000.0,
        reserve_quote=5_000_000.0 * price_native,
        observed_at=time.time(),
    )


def engine_config(max_evaluations: int = 24) -> Config:
    config = Config()
    config.runtime.max_evaluations_per_tick = max_evaluations
    config.rotation.enabled = False
    return config
