"""A short offline engine run against scripted venues, for report reconciliation.

Nothing touches a network: KuCoin, the feed and the chain are stubs written
here (not imported from tests/). Two routes on bsc, a two-point TKN/USDT pool
and a triangular TKN2/WBNB pool, sit in a standing gap that alternates by a
few bps each cycle so the repeat guard lets the engine trade again. The flow
is one-directional, so buckets empty and the rotation rules (with patience
and delays shortened to fractions of a second) fire, paying withdrawal fees
and deposit gas.

    venv/Scripts/python.exe -m audit4.phase1.synthetic_run
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import replace

from arbsim.config import Config
from arbsim.core.models import ChainToken, DexPool, Route, Strategy
from arbsim.core.orderbook import Level, OrderBook
from arbsim.exchanges.evm_rpc import ChainPrice
from arbsim.report.aggregate import summarise
from arbsim.report.render import write_outputs
from arbsim.sim.engine import SimulationEngine

OUT = os.path.join(os.path.dirname(__file__), "outputs", "synthetic_run")

BNB = 600.0
POOL1 = "0xPOOLONE"
POOL2 = "0xPOOLTWO"


def _book(symbol: str, mid: float, levels: int = 20, usd_per_level: float = 400.0,
          seq: int = 0) -> OrderBook:
    half = mid * 0.0005
    step = mid * 0.0004
    bids = tuple(Level(mid - half - i * step, usd_per_level / mid) for i in range(levels))
    asks = tuple(Level(mid + half + i * step, usd_per_level / mid) for i in range(levels))
    return OrderBook(symbol=symbol, bids=bids, asks=asks, sequence=seq)


class Venue:
    """KuCoin + chain stub. The CEX sits ~3% above the pool (sell on the CEX)."""

    def __init__(self) -> None:
        self.cycle = 0

    # -- KuCoin ------------------------------------------------------------
    def _mids(self):
        return {"TKN-USDT": 2.06, "TKN2-USDT": 0.515, "BNB-USDT": BNB}

    async def fetch_tickers(self) -> dict:
        out = {}
        coef = {"TKN-USDT": "3", "TKN2-USDT": "2", "BNB-USDT": "1"}
        for sym, mid in self._mids().items():
            out[sym] = {"buy": str(mid * 0.9995), "sell": str(mid * 1.0005),
                        "takerFeeRate": "0.001", "makerFeeRate": "0.001",
                        "takerCoefficient": coef[sym], "makerCoefficient": coef[sym]}
        return out

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        self.cycle += 1
        mids = self._mids()
        return {s: _book(s, mids[s], seq=self.cycle,
                         usd_per_level=50_000.0 if s == "BNB-USDT" else 400.0)
                for s in symbols if s in mids}

    # -- chain -------------------------------------------------------------
    def supports(self, chain: str) -> bool:
        return chain == "bsc"

    async def read_prices(self, requests):
        wiggle = 1.0 + (0.001 if self.cycle % 2 else 0.0)  # 10 bps, defeats the repeat guard
        prices = {}
        for chain, address, _b, _q in requests:
            key = f"{chain}:{address.lower()}"
            if address.lower() == POOL1.lower():
                p = 2.0 * wiggle
                prices[key] = ChainPrice(chain=chain, address=address, kind="v2", price_native=p,
                                         reserve_base=2_000_000.0, reserve_quote=2_000_000.0 * p,
                                         observed_at=time.time())
            elif address.lower() == POOL2.lower():
                p = 0.5 / BNB * wiggle
                prices[key] = ChainPrice(chain=chain, address=address, kind="v3", price_native=p,
                                         observed_at=time.time())
        return prices


class Feed:
    """The feed follows the same wiggle, so the screen sees the pool move too."""

    def __init__(self, venue: Venue) -> None:
        self.venue = venue

    async def refresh_pools(self, pools) -> dict:
        wiggle = 1.0 + (0.001 if (self.venue.cycle + 1) % 2 else 0.0)
        out = {}
        for pool in pools:
            base_price = 2.0 if pool.pair_address == POOL1 else 0.5 / BNB
            usd = 2.0 if pool.pair_address == POOL1 else 0.5
            out[pool.pair_address.lower()] = replace(
                pool, price_native=base_price * wiggle, price_usd=usd * wiggle,
                reserve_quote=pool.reserve_base * base_price * wiggle,
                reserve_source=pool.reserve_source if pool.reserve_source == "reported" else "synthetic",
                fetched_at=time.time())
        return out


def _routes():
    p1 = DexPool(pair_address=POOL1, chain_id="bsc", dex_id="pancakeswap", labels=("v2",),
                 base_symbol="TKN", base_address="0xt1", quote_symbol="USDT",
                 quote_address="0xusdt", price_native=2.0, price_usd=2.0,
                 reserve_base=2_000_000.0, reserve_quote=4_000_000.0, liquidity_usd=8_000_000.0,
                 volume_24h_usd=5e6, txns_24h=5000, created_at_ms=0, fee=0.0025)
    p2 = DexPool(pair_address=POOL2, chain_id="bsc", dex_id="pancakeswap", labels=("v3",),
                 base_symbol="TKN2", base_address="0xt2", quote_symbol="WBNB",
                 quote_address="0xwbnb", price_native=0.5 / BNB, price_usd=0.5,
                 reserve_base=4_000_000.0, reserve_quote=4_000_000.0 * 0.5 / BNB,
                 liquidity_usd=4_000_000.0, volume_24h_usd=5e6, txns_24h=5000,
                 created_at_ms=0, fee=0.0005)
    r1 = Route(token_symbol="TKN", strategy=Strategy.TWO_POINT, pool=p1, cex_symbol="TKN-USDT",
               chain_token=ChainToken("TKN", "bsc", "0xt1", withdrawal_fee=0.5),
               quote_chain_token=ChainToken("USDT", "bsc", "0xusdt", withdrawal_fee=1.0),
               gas_usd=0.02, cex_volume_24h_usd=5e6)
    r2 = Route(token_symbol="TKN2", strategy=Strategy.TRIANGULAR, pool=p2,
               cex_symbol="TKN2-USDT", bridge_symbol="BNB-USDT",
               chain_token=ChainToken("TKN2", "bsc", "0xt2", withdrawal_fee=2.0),
               quote_chain_token=ChainToken("BNB", "bsc", "0xwbnb", withdrawal_fee=0.0005),
               gas_usd=0.02, cex_volume_24h_usd=5e6)
    return [r1, r2]


def config(duration: float = 4.0) -> Config:
    c = Config()
    c.runtime.duration_seconds = duration
    c.runtime.poll_interval_seconds = 0.05
    c.capital.max_participation_rate = 0.0
    c.execution.model_drift = False
    c.execution.model_own_impact = False
    c.execution.model_book_memory = False
    c.rotation.patience_seconds = 0.2
    c.rotation.withdrawal_delay_seconds = {"bsc": 0.3}
    c.rotation.deposit_delay_seconds = {"bsc": 0.3}
    c.gas.read_from_chain = False
    return c


def run(duration: float = 4.0, write: bool = True):
    cfg = config(duration)
    venue = Venue()
    engine = SimulationEngine(routes=_routes(), kucoin=venue, dexscreener=Feed(venue), config=cfg,
                              rpc=venue)
    result = asyncio.run(engine.run())
    summary = summarise(result, cfg)
    if write:
        write_outputs(summary, result, OUT)
    return engine, result, summary, cfg


if __name__ == "__main__":
    engine, result, summary, cfg = run()
    print("trades", len(result.trades), "gross", summary.total_gross_profit_usd,
          "travel", summary.total_travel_cost_usd, "net", summary.total_profit_usd)
    for bot in engine.bots.values():
        print(bot.route.route_id, len(bot.trades), "rot", bot.stats.rotations,
              "unearned", bot.stats.rotations_unearned, "refused", bot.stats.rotations_refused,
              "inv", bot.inventory.as_dict())
