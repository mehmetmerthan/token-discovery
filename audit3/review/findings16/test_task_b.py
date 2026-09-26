"""Task B reproductions (new defects) and verifications (no defect) in discovery/, dexscreener, evm_rpc,
report/. Offline; fakes only. Each test asserts CURRENT behaviour; the docstring says why it matters.

Run: venv/Scripts/python.exe -m pytest -v -o addopts="" -p no:cacheprovider audit3/review/findings16/test_task_b.py
"""
from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from harness import (FakeDex, FakeKucoin, FakeRpc, book, chain_price, engine_config,  # noqa: E402
                     two_point_route)

from arbsim.config import Config  # noqa: E402
from arbsim.core.models import Strategy  # noqa: E402
from arbsim.discovery.routes import normalise_quote_symbol  # noqa: E402
from arbsim.exchanges.evm_rpc import EvmRpcClient, RpcReverted  # noqa: E402
from arbsim.report.aggregate import summarise  # noqa: E402
from arbsim.report.render import render_summary  # noqa: E402
from arbsim.sim.bot import RouteBot  # noqa: E402
from arbsim.sim.engine import SimulationEngine, SimulationResult  # noqa: E402
from arbsim.sim.quoting import reference_price_usd  # noqa: E402
from tests.factories import make_book, make_chain_token, make_pool, make_route  # noqa: E402


def word(value: int) -> str:
    return format(value, "064x")


def fake_pool_rpc(token0: str, token1: str, dec0: int, dec1: int, reserves=None, sqrt_price=None,
                  stable=None, factory=None, fee_pips=None, getfee=None):
    """An EvmRpcClient whose eth_calls answer from a table (no network)."""
    client = EvmRpcClient()

    async def call(chain, to, data, block_tag="latest"):
        if data == "0x0dfe1681":
            return "0x" + token0[2:].rjust(64, "0")
        if data == "0xd21220a7":
            return "0x" + token1[2:].rjust(64, "0")
        if data == "0x313ce567":
            return "0x" + word(dec0 if to.lower() == token0.lower() else dec1)
        if data == "0x0902f1ac" and reserves is not None:
            return "0x" + word(reserves[0]) + word(reserves[1]) + word(1)
        if data == "0x3850c7bd" and sqrt_price is not None:
            return "0x" + word(sqrt_price) + word(0) + word(0) * 5
        if data == "0xddca3f43" and fee_pips is not None:
            return "0x" + word(fee_pips)
        if data == "0x22be3de1" and stable is not None:
            return "0x" + word(1 if stable else 0)
        if data == "0xc45a0155" and factory is not None:
            return "0x" + factory[2:].rjust(64, "0")
        if data.startswith("0xcc56b2c5") and getfee is not None:
            return "0x" + word(getfee)
        raise RpcReverted("execution reverted")

    client.call = call
    return client


# ------------------------------------------------------------------ verification: orientation / decimals
class TestReadPriceOrientation:
    def test_v2_inverted_pair_with_different_decimals(self):
        """token0 = USDT (18 dp on BSC), token1 = TOKEN (9 dp); route base = TOKEN. 1,000,000 USDT and
        50,000,000 TOKEN -> 0.02 USDT per TOKEN, reserves oriented base/quote. Correct."""
        usdt, tkn = "0x" + "55" * 20, "0x" + "a1" * 20
        client = fake_pool_rpc(usdt, tkn, 18, 9, reserves=(1_000_000 * 10**18, 50_000_000 * 10**9))
        reading = asyncio.run(client.read_price("bsc", "0x" + "ee" * 20, tkn, usdt))
        assert reading.price_native == pytest.approx(0.02)
        assert (reading.reserve_base, reading.reserve_quote) == pytest.approx((50_000_000, 1_000_000))

    def test_v3_sqrt_price_inverted_with_decimals(self):
        """token0 = WETH (18), token1 = TOKEN (6); 1 WETH = 50,000 TOKEN -> base TOKEN priced
        2e-5 WETH. sqrtPriceX96 = sqrt(50,000 * 10**6 / 10**18) * 2**96."""
        weth, tkn = "0x" + "c0" * 20, "0x" + "0b" * 20
        import math
        sqrt_price = int(math.sqrt(50_000 * 10**6 / 10**18) * 2**96)
        client = fake_pool_rpc(weth, tkn, 18, 6, sqrt_price=sqrt_price, fee_pips=500)
        reading = asyncio.run(client.read_price("ethereum", "0x" + "dd" * 20, tkn, weth))
        assert reading.price_native == pytest.approx(1 / 50_000, rel=1e-9)
        assert reading.fee_bps == 5.0 and reading.reserve_base is None


# ------------------------------------------------------------------ B2 Solidly stable pool priced as x*y=k
class TestSolidlyStablePoolPrice:
    def test_stable_pool_is_priced_by_the_reserve_ratio(self):
        """Aerodrome/Velodrome/Thena 'stable' pools use x^3*y + x*y^3 = k. read_price() prices every
        'solidly' pool from getReserves as reserve1/reserve0 (evm_rpc.py:770-779). With 510k/490k the
        constant-product ratio is 0.9608 while the curve's marginal price is 0.99998: a 392 bps
        phantom gap on a USDC route."""
        usdc, usdt, factory = "0x" + "c1" * 20, "0x" + "d2" * 20, "0x" + "fa" * 20
        client = fake_pool_rpc(usdc, usdt, 6, 6, reserves=(510_000 * 10**6, 490_000 * 10**6),
                               stable=True, factory=factory, getfee=5)
        reading = asyncio.run(client.read_price("bsc", "0x" + "5a" * 20, usdc, usdt))
        assert reading.kind == "solidly" and reading.stable is True
        x, y = 0.51, 0.49
        curve_price = (3 * x * x * y + y ** 3) / (x ** 3 + 3 * x * y * y)
        assert reading.price_native == pytest.approx(490 / 510)
        assert curve_price == pytest.approx(0.99998, abs=1e-5)
        assert (1 - reading.price_native / curve_price) * 1e4 == pytest.approx(392, abs=1)

    def test_the_phantom_gap_is_booked_by_the_bot_on_a_confirmed_snapshot(self):
        """After the engine adopts the chain snapshot, _reference_is_trustworthy compares the chain price
        with price_usd scaled by the same chain price, so it cannot object; the believability guard only
        has the absolute 1,000 bps cap until 60 screen samples exist. The bot books $9.70 (388 bps) on $250, the inventory bucket."""
        feed = make_pool(base_symbol="USDC", quote_symbol="USDT", price_native=0.99998, price_usd=0.99998,
                         reserve_base=5_000_000.0, liquidity_usd=10_000_000.0, chain_id="bsc",
                         dex_id="thena", fee=0.0005)
        chain = feed.repriced(price_native=490 / 510, reserve_base=510_000.0, reserve_quote=490_000.0,
                              fee_bps=5.0, observed_at=time.time())
        route = make_route(pool=chain, token_symbol="USDC", cex_symbol="USDC-USDT", gas_usd=0.006)
        route.cex_volume_24h_usd = 500_000_000.0
        route.cex_taker_fee = route.cex_maker_fee = 0.001
        bot = RouteBot(route, Config())
        bot.started_at = time.time() - 3_600
        now = time.time()
        cex = make_book(mid=0.99995, spread_bps=1.0, size_per_level=1_000_000.0, symbol="USDC-USDT", sequence=1)
        assert bot._reference_is_trustworthy(reference_price_usd(route, chain.to_pool(), 1.0))
        assert bot.evaluate(chain.to_pool(), cex, None, 1.0, now, price_source="chain") == []
        bot.observe_chain(now + 6, chain.to_pool())
        cex2 = replace(cex, sequence=2)
        records = bot.evaluate(chain.to_pool(), cex2, None, 1.0, now + 12, price_source="chain")
        assert len(records) == 1
        assert records[0].profit_usd > 9.0 and records[0].notional_usd == pytest.approx(250.0)


# ------------------------------------------------------------------ B4 liquid-staking tokens mapped to ETH
class TestLiquidStakingQuoteMappedToEth:
    def test_wsteth_and_weeth_are_normalised_to_eth(self):
        """config.py WRAPPED_NATIVE_MAP maps WSTETH and WEETH to ETH, so a TOKEN/wstETH pool becomes a
        triangular route hedged with ETH-USDT and priced at the ETH price. wstETH is ~1.2 ETH, weETH
        ~1.07: the rebuilt reference is 17% (7%) off the feed, so the route is rejected as 'reference
        mismatch' on every tick (runs/real1: 1INCH/WSTETH 14,341 of 14,341 ticks). Dead, not booked."""
        assert normalise_quote_symbol("WSTETH") == "ETH"
        assert normalise_quote_symbol("WEETH") == "ETH"
        eth_usd, wsteth_usd = 2_700.0, 2_700.0 * 1.21
        pool = make_pool(quote_symbol="WSTETH", price_native=0.0001, price_usd=0.0001 * wsteth_usd,
                         reserve_base=10_000_000.0)
        route = make_route(strategy=Strategy.TRIANGULAR, pool=pool, bridge_symbol="ETH-USDT")
        bot = RouteBot(route, Config())
        reference = reference_price_usd(route, pool.to_pool(), eth_usd)
        assert abs(reference / pool.price_usd - 1) == pytest.approx(1 - 1 / 1.21, rel=1e-6)
        assert not bot._reference_is_trustworthy(reference)


# ------------------------------------------------------------------ B5 report calls never-read pools unreadable
class TestReportLabelsNeverEvaluatedRoutesUnreadable:
    def test_quiet_readable_route_is_reported_as_unreadable(self):
        """A readable route whose screen never reached the threshold (or never won one of the 24 slots)
        has chain_confirmed_cycles == 0, so RouteSummary.is_tradeable is False and the verdict says
        'EXCLUDED: pool cannot be read on chain ... Uniswap V4 ... Curve', score 0 -- although the
        engine never asked the chain (engine.unreadable_pool_routes is empty)."""
        async def run():
            routes = [two_point_route(0)]
            kucoin, dex, rpc = FakeKucoin(), FakeDex(), FakeRpc()
            config = engine_config()
            engine = SimulationEngine(routes, kucoin, dex, config, rpc=rpc)
            ticks = []
            started = time.time()
            for tick in range(5):
                bid = 2.0 * (1 + 3 / 1e4)  # a 3 bps edge: under the 10 bps screen threshold
                kucoin.tickers["T00-USDT"] = {"buy": str(bid), "sell": str(bid * 1.001)}
                rpc.prices["bsc:0xpair00"] = chain_price(routes[0], 2.0)
                routes[0].pool.fetched_at = time.time()
                ticks.append(await engine._tick(tick))
            result = SimulationResult(bots=engine.bots, ticks=ticks, started_at=started,
                                      ended_at=time.time(), config=config)
            return engine, summarise(result, config, {})
        engine, summary = asyncio.run(run())
        assert engine.unreadable_pool_routes == set()
        token = summary.tokens[0]
        assert token.edge_p90_bps > 0 and not token.is_tradeable and token.score() == 0.0
        text = render_summary(summary)
        assert "EXCLUDED: pool cannot be read on" in text and "T00" in text.split("EXCLUDED")[1]


# ------------------------------------------------------------------ B11 CAP$ ignores the measured ceiling
class TestCapacityIgnoresMeasuredCeiling:
    def test_capacity_is_300_on_a_route_the_router_honours_to_50(self):
        """aggregate._route_capacity (aggregate.py:998-1024) takes min(nominal, synthetic DEX depth,
        CEX depth) and never route.max_notional_usd, so CAP$ and the SUST$/HR built on it report $300
        for a route the depth audit capped at $50 (runs/real1: AKE and BR; CHIP capped at $250)."""
        from arbsim.report.aggregate import _route_capacity
        route = make_route(pool=make_pool(reserve_base=50_000_000.0, liquidity_usd=200_000_000.0))
        route = replace(route, max_notional_usd=50.0)
        bot = RouteBot(route, Config())
        bot.last_book = make_book(mid=2.0, size_per_level=1_000_000.0)
        assert _route_capacity(bot, Config(), 300.0) == pytest.approx(300.0)
        assert bot._cap_to_measured_depth(300.0) == 50.0  # what the engine would actually send


# ------------------------------------------------------------------ B13 fee audit counts V2 pools as unread
class TestFeeAuditCountsV2AsUnread:
    def test_constant_product_pool_is_reported_as_an_unverified_fee(self):
        """fees.py:113 stores identity.fee_bps (None for every plain V2 pool) and fees.py:124-127 then
        files the route under 'unreadable', so the start-up message says the pool 'kept an assumed fee;
        its cost is unverified' although the module's own docstring says the V2 venue fee is correct."""
        from arbsim.discovery.fees import PoolFeeReader
        from arbsim.exchanges.evm_rpc import PoolIdentity

        class Rpc:
            def supports(self, chain):
                return True

            async def identity(self, chain, address):
                return PoolIdentity(chain=chain, address=address, token0="0x1", token1="0x2",
                                    decimals0=18, decimals1=18, kind="v2", fee_bps=None)

        reader = PoolFeeReader(Rpc())
        routes = asyncio.run(reader.apply([make_route(pool=make_pool(dex_id="pancakeswap", fee=0.0025))]))
        assert reader.audit.unreadable == ["TKN"] and routes[0].pool.fee == 0.0025


# ------------------------------------------------------------------ B10 interrupted run header
class TestInterruptedRunHeader:
    def test_interrupt_path_reports_zero_cycles(self):
        """cli.py:486-490 rebuilds a SimulationResult without the ticks after Ctrl-C, so the header says
        'over 0 monitoring cycles' for a run that ran for hours (summarise() counts len(result.ticks))."""
        config = Config()
        bot = RouteBot(make_route(), config)
        result = SimulationResult(bots={bot.route.route_id: bot}, started_at=time.time() - 7_200,
                                  ended_at=time.time())
        summary = summarise(result, config, {})
        assert summary.tick_count == 0 and summary.duration_seconds == pytest.approx(7_200, abs=5)
        assert "over 0 monitoring cycles" in render_summary(summary)
