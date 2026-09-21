"""The depth audit prices its model from the chain and asks both directions.

The production auditor compared a feed-priced model against a live router,
so the feed's ~30 s lag was charged as depth shortfall against a 25 bps
tolerance, and it quoted only the sell side while the engine trades both.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import pytest

from arbsim.core.amm import Side, amount_out
from arbsim.discovery import depth as depth_module
from arbsim.discovery.depth import DepthAuditor
from arbsim.exchanges.evm_rpc import ChainPrice, PoolIdentity
from arbsim.live.dex_quote import RouterQuote, router_for

from .factories import make_pool, make_route


@dataclass
class _Identity:
    token0: str = "0xbase"
    token1: str = "0xquote"
    decimals0: int = 18
    decimals1: int = 18
    kind: str = "v2"
    fee_bps: float | None = None
    stable: bool | None = None
    factory: str = ""


class _Rpc:
    """Answers identity and a chain price; quotes are patched separately."""

    def __init__(self, chain_price: float | None, reserve_base: float = 1_000_000.0):
        self.chain_price = chain_price
        self.reserve_base = reserve_base

    async def identity(self, chain, address):
        return _Identity()

    async def read_price(self, chain, address, base, quote):
        if self.chain_price is None:
            return None
        return ChainPrice(
            chain=chain,
            address=address,
            kind="v2",
            price_native=self.chain_price,
            reserve_base=self.reserve_base,
            reserve_quote=self.reserve_base * self.chain_price,
            observed_at=time.time(),
        )


class _NoReader:
    async def identity(self, chain, address):
        return _Identity()


def _route(feed_price: float = 2.0):
    pool = make_pool(
        price_native=feed_price,
        price_usd=feed_price,
        reserve_base=1_000_000.0,
        chain_id="bsc",
        dex_id="pancakeswap",
    )
    return make_route(pool=pool)


def _patch_quoter(monkeypatch, asked: list, fail_buy_above: float | None = None):
    """Honour the model exactly, except optionally the buy side above a size."""

    async def quote(rpc, chain, dex, token_in, token_out, amount_in_raw,
                    decimals_in, decimals_out, model_out, **kwargs):
        amount_in = amount_in_raw / 10**decimals_in
        asked.append((token_in, token_out, amount_in, model_out))
        out = model_out
        if fail_buy_above is not None and token_in == "0xquote" and amount_in > fail_buy_above:
            out = model_out * 0.9
        return RouterQuote(amount_in=amount_in, amount_out=out, model_out=model_out, router="r")

    monkeypatch.setattr(depth_module, "quote_exact_in", quote)


class TestBothDirections:
    def test_every_size_is_asked_in_both_directions(self, monkeypatch):
        asked: list = []
        _patch_quoter(monkeypatch, asked)
        auditor = DepthAuditor(_Rpc(chain_price=2.0))
        routes = asyncio.run(auditor.apply([_route()]))
        assert routes[0].max_notional_usd == pytest.approx(1_000.0)
        sells = [a for a in asked if a[0] == "0xbase"]
        buys = [a for a in asked if a[0] == "0xquote"]
        assert len(sells) == len(auditor.ladder)
        assert len(buys) == len(auditor.ladder)

    def test_the_ceiling_is_the_size_both_sides_honour(self, monkeypatch):
        asked: list = []
        # The buy side pays 10% short above $100 of quote.
        _patch_quoter(monkeypatch, asked, fail_buy_above=100.0)
        auditor = DepthAuditor(_Rpc(chain_price=2.0))
        routes = asyncio.run(auditor.apply([_route()]))
        assert routes[0].max_notional_usd == pytest.approx(100.0)
        assert auditor.audit.capped and auditor.audit.capped[0][1] == pytest.approx(100.0)

    def test_the_buy_side_is_sized_in_quote_units(self, monkeypatch):
        asked: list = []
        _patch_quoter(monkeypatch, asked)
        asyncio.run(DepthAuditor(_Rpc(chain_price=2.0)).apply([_route()]))
        first_buy = next(a for a in asked if a[0] == "0xquote")
        # $25 of a $1 quote token is 25 quote units; the model output is base.
        assert first_buy[2] == pytest.approx(25.0)
        pool = _route().pool.to_pool()
        assert first_buy[3] == pytest.approx(amount_out(pool, 25.0, Side.BUY_BASE), rel=1e-9)


class TestChainPricing:
    def test_the_model_is_priced_from_the_chain_not_the_feed(self, monkeypatch):
        asked: list = []
        _patch_quoter(monkeypatch, asked)
        # Feed says 2.0, chain says 2.2: the model quantity for $25 must
        # come from the chain price.
        asyncio.run(DepthAuditor(_Rpc(chain_price=2.2)).apply([_route(feed_price=2.0)]))
        first_sell = next(a for a in asked if a[0] == "0xbase")
        assert first_sell[2] == pytest.approx(25.0 / 2.2)

    def test_without_a_reader_the_feed_price_still_serves(self, monkeypatch):
        asked: list = []
        _patch_quoter(monkeypatch, asked)
        routes = asyncio.run(DepthAuditor(_NoReader()).apply([_route(feed_price=2.0)]))
        assert routes[0].max_notional_usd == pytest.approx(1_000.0)
        first_sell = next(a for a in asked if a[0] == "0xbase")
        assert first_sell[2] == pytest.approx(12.5)

    def test_a_failed_chain_read_falls_back_to_the_feed(self, monkeypatch):
        asked: list = []
        _patch_quoter(monkeypatch, asked)
        routes = asyncio.run(DepthAuditor(_Rpc(chain_price=None)).apply([_route()]))
        assert routes[0].max_notional_usd == pytest.approx(1_000.0)


class TestTraderJoe:
    def test_the_avalanche_router_is_registered(self):
        assert router_for("avalanche", "traderjoe") == "0x60aE616a2155Ee3d9A68541Ba4544862310933d4"
