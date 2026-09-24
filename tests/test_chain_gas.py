"""Gas is read from the chain, not assumed.

``CHAIN_GAS_USD`` was a static table 5-26 times above what a swap cost on
2026-09-23 (BSC 0.05 gwei x ~150k gas x BNB ~$766 = ~$0.006 against $0.15).
Gas sets the break-even and the smallest economic trade, so an assumed
value here decides which trades exist. The engine now reads ``eth_gasPrice``
per chain at start and on an interval, prices it with the native token's
ticker, and falls back to the (updated) table when a read fails.
"""

from __future__ import annotations

import asyncio

import pytest

from arbsim.config import Config
from arbsim.core.costs import CHAIN_GAS_USD, SWAP_GAS_UNITS, gas_usd_from_price
from arbsim.sim.engine import SimulationEngine

from .factories import make_book, make_pool, make_route
from .test_chain_confirmation import StubDex, StubRpc, chain_price
from .test_conditional_drift import MutableKuCoin


class GasRpc(StubRpc):
    def __init__(self, *args, gas_wei=None, fail=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.gas_wei = gas_wei
        self.fail = fail
        self.gas_reads: list[str] = []

    async def gas_price(self, chain: str) -> int:
        self.gas_reads.append(chain)
        if self.fail:
            raise RuntimeError("node down")
        return self.gas_wei


def _engine(rpc, config=None, eth_mid: float = 3_000.0):
    config = config or Config()
    config.runtime.duration_seconds = 0.35
    config.runtime.poll_interval_seconds = 0.1
    pool = make_pool(
        price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0,
        chain_id="base", base_address="0xbase", quote_address="0xquote",
    )
    pool.pair_address = "0xPOOL"
    route = make_route(pool=pool, gas_usd=CHAIN_GAS_USD["base"])
    tickers = {"TKN-USDT": {"buy": "2.059", "sell": "2.061"}}
    if eth_mid:
        tickers["ETH-USDT"] = {"buy": str(eth_mid - 1.0), "sell": str(eth_mid + 1.0)}
    kucoin = MutableKuCoin(tickers, {"TKN-USDT": make_book(mid=2.06, size_per_level=50_000.0)})
    engine = SimulationEngine(
        routes=[route], kucoin=kucoin, dexscreener=StubDex(), config=config, rpc=rpc
    )
    return engine, route


def _rpc(**kwargs):
    return GasRpc({"base:0xpool": chain_price("0xPOOL", 2.0)}, **kwargs)


class TestTheConversion:
    def test_the_measured_bsc_swap(self):
        """0.05 gwei x 150k gas x $766 BNB is about $0.006."""
        assert gas_usd_from_price(0.05e9, 766.0) == pytest.approx(0.005745, rel=1e-6)
        assert SWAP_GAS_UNITS == 150_000

    def test_nothing_known_is_nothing_charged(self):
        assert gas_usd_from_price(0, 766.0) == 0.0
        assert gas_usd_from_price(0.05e9, 0.0) == 0.0

    def test_the_fallback_table_carries_the_measured_values(self):
        assert CHAIN_GAS_USD["bsc"] == pytest.approx(0.006)
        assert CHAIN_GAS_USD["ethereum"] == pytest.approx(0.05)
        assert CHAIN_GAS_USD["base"] == pytest.approx(0.023)
        assert CHAIN_GAS_USD["arbitrum"] == pytest.approx(0.031)


class TestTheEngineReadsIt:
    def test_the_route_is_priced_from_the_chain_and_labelled(self):
        rpc = _rpc(gas_wei=10_000_000)  # 0.01 gwei
        engine, route = _engine(rpc)
        result = asyncio.run(engine.run())
        expected = 10_000_000 * 150_000 / 1e18 * 3_000.0
        assert route.gas_usd == pytest.approx(expected)
        assert engine.gas_readings["base"]["source"] == "chain"
        assert engine.gas_readings["base"]["gas_price_gwei"] == pytest.approx(0.01)
        bot = engine.bots[route.route_id]
        assert bot.gas_source == "chain"
        assert result.trades, "the 3% gap should trade"
        for trade in result.trades:
            assert trade.gas_source == "chain"
            assert trade.as_dict()["gas_source"] == "chain"
            assert trade.costs["gas_usd"] == pytest.approx(expected, abs=1e-4)

    def test_it_is_read_once_per_refresh_interval(self):
        rpc = _rpc(gas_wei=10_000_000)
        engine, _ = _engine(rpc)
        asyncio.run(engine.run())
        assert rpc.gas_reads == ["base"]

    def test_a_failed_read_falls_back_to_the_table(self):
        rpc = _rpc(fail=True)
        engine, route = _engine(rpc)
        asyncio.run(engine.run())
        assert route.gas_usd == pytest.approx(CHAIN_GAS_USD["base"])
        assert engine.gas_readings["base"]["source"] == "table"
        assert engine.bots[route.route_id].gas_source == "table"
        assert engine.gas_read_failures == 1

    def test_a_failed_re_read_keeps_the_last_chain_reading(self):
        """Review of 2026-09-24: an Ethereum read at $1.20 a swap went to the
        table's $0.05 on one failed call. The last reading now stands in,
        labelled stale, re-priced at the current native price, for up to
        three refreshes; after that the table is used."""
        from arbsim.sim.engine import GAS_STALE_REFRESHES

        rpc = _rpc(gas_wei=2_000_000_000)  # 2 gwei
        engine, route = _engine(rpc)
        refresh = engine.config.gas.refresh_seconds
        asyncio.run(engine._refresh_gas(1_000.0, {"ETH": 4_000.0}))
        good = 2_000_000_000 * 150_000 / 1e18 * 4_000.0
        assert route.gas_usd == pytest.approx(good)
        rpc.fail = True
        asyncio.run(engine._refresh_gas(1_000.0 + refresh + 1.0, {"ETH": 4_400.0}))
        assert engine.gas_readings["base"]["source"] == "chain-stale"
        assert engine.bots[route.route_id].gas_source == "chain-stale"
        assert route.gas_usd == pytest.approx(good * 1.1)
        assert engine.gas_readings["base"]["at"] == pytest.approx(1_000.0)
        # Second engine review: refreshes land a little after each interval,
        # and an age limit of three intervals sent the third failure (at
        # +1,801.5 s) to the table. Three failures stand in; the fourth does not.
        for n in range(2, GAS_STALE_REFRESHES + 1):
            when = 1_000.0 + n * refresh + 1.5 * n
            asyncio.run(engine._refresh_gas(when, {"ETH": 4_400.0}))
            assert engine.gas_readings["base"]["source"] == "chain-stale", n
            assert engine.gas_readings["base"]["failed_refreshes"] == n
            assert route.gas_usd == pytest.approx(good * 1.1)
        late = 1_000.0 + (GAS_STALE_REFRESHES + 1) * refresh + 6.0
        asyncio.run(engine._refresh_gas(late, {"ETH": 4_400.0}))
        assert engine.gas_readings["base"]["source"] == "table"
        assert route.gas_usd == pytest.approx(CHAIN_GAS_USD["base"])
        assert engine.gas_read_failures == GAS_STALE_REFRESHES + 1

    def test_a_good_read_resets_the_failure_count(self):
        from arbsim.sim.engine import GAS_STALE_REFRESHES

        rpc = _rpc(gas_wei=2_000_000_000)
        engine, route = _engine(rpc)
        refresh = engine.config.gas.refresh_seconds
        now = 1_000.0
        asyncio.run(engine._refresh_gas(now, {"ETH": 4_000.0}))
        for _ in range(2):
            rpc.fail = True
            for _ in range(GAS_STALE_REFRESHES):
                now += refresh + 1.0
                asyncio.run(engine._refresh_gas(now, {"ETH": 4_000.0}))
                assert engine.gas_readings["base"]["source"] == "chain-stale"
            rpc.fail = False
            now += refresh + 1.0
            asyncio.run(engine._refresh_gas(now, {"ETH": 4_000.0}))
            assert engine.gas_readings["base"]["source"] == "chain"

    def test_a_long_pause_is_not_bridged_by_an_old_reading(self):
        from arbsim.sim.engine import GAS_STALE_REFRESHES

        rpc = _rpc(gas_wei=2_000_000_000)
        engine, route = _engine(rpc)
        refresh = engine.config.gas.refresh_seconds
        asyncio.run(engine._refresh_gas(1_000.0, {"ETH": 4_000.0}))
        rpc.fail = True
        later = 1_000.0 + (GAS_STALE_REFRESHES + 1) * refresh + 1.0
        asyncio.run(engine._refresh_gas(later, {"ETH": 4_000.0}))
        assert engine.gas_readings["base"]["source"] == "table"

    def test_no_native_price_falls_back_to_the_table(self):
        rpc = _rpc(gas_wei=10_000_000)
        engine, route = _engine(rpc, eth_mid=0.0)
        asyncio.run(engine.run())
        assert engine.gas_readings["base"]["source"] == "table"
        assert route.gas_usd == pytest.approx(CHAIN_GAS_USD["base"])

    def test_a_configured_override_is_not_read(self):
        config = Config()
        config.fees.gas_overrides = {"base": 0.5}
        rpc = _rpc(gas_wei=10_000_000)
        engine, route = _engine(rpc, config=config)
        route.gas_usd = 0.5
        asyncio.run(engine.run())
        assert rpc.gas_reads == []
        assert route.gas_usd == pytest.approx(0.5)
        assert engine.bots[route.route_id].gas_source == "config"

    def test_switched_off_it_keeps_the_table(self):
        config = Config()
        config.gas.read_from_chain = False
        rpc = _rpc(gas_wei=10_000_000)
        engine, route = _engine(rpc, config=config)
        asyncio.run(engine.run())
        assert rpc.gas_reads == []
        assert engine.bots[route.route_id].gas_source == "table"

    def test_the_settings_load_from_config_yaml(self):
        config = Config.load("config.yaml")
        assert config.gas.read_from_chain is True
        assert config.gas.refresh_seconds == 600.0
        assert config.gas.swap_gas_units == 150_000
