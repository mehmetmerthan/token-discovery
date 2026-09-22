"""A token the exchange has stopped moving cannot be arbitraged.

KuCoin suspended COQ deposits and withdrawals on Avalanche during the
24-hour run of 2026-09-22. The route had been checked once, at discovery,
and kept trading inventory it could never rebalance. The exchange is now
asked again every half hour, and a suspended asset stops its route from
opening new cycles until it is re-enabled.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from arbsim.config import Config
from arbsim.core.models import ChainToken
from arbsim.exchanges.kucoin import CurrencyChains
from arbsim.sim.bot import RouteBot
from arbsim.sim.engine import SimulationEngine

from .factories import make_book, make_chain_token, make_pool, make_route


def _book():
    from arbsim.core.orderbook import Level, OrderBook

    return OrderBook(
        symbol="TKN-USDT",
        bids=(Level(2.059, 100_000.0), Level(1.90, 100_000.0)),
        asks=(Level(2.07, 100_000.0),),
        timestamp_ms=1,
    )


class TestTheBotRefuses:
    def test_a_suspended_token_opens_no_cycle(self):
        route = make_route()
        route.chain_token = make_chain_token(withdrawal_enabled=False)
        bot = RouteBot(route, Config())
        pool = make_pool(price_native=2.0, price_usd=2.0).to_pool()
        assert bot.evaluate(pool, _book(), None, 1.0, time.time()) == []
        assert bot.stats.declined_transfers_suspended == 1

    def test_a_suspended_quote_asset_also_stops_it(self):
        route = make_route()
        route.quote_chain_token = make_chain_token(symbol="USDC", deposit_enabled=False)
        bot = RouteBot(route, Config())
        pool = make_pool(price_native=2.0, price_usd=2.0).to_pool()
        assert bot.evaluate(pool, _book(), None, 1.0, time.time()) == []
        assert bot.stats.declined_transfers_suspended == 1

    def test_an_enabled_token_trades(self):
        bot = RouteBot(make_route(), Config())
        pool = make_pool(price_native=2.0, price_usd=2.0).to_pool()
        assert len(bot.evaluate(pool, _book(), None, 1.0, time.time())) == 1

    def test_an_unknown_quote_listing_is_not_a_suspension(self):
        route = make_route()
        assert route.quote_chain_token is None
        bot = RouteBot(route, Config())
        assert not bot._transfers_suspended()


class StubKuCoin:
    def __init__(self, tickers: dict, books: dict, currencies: dict) -> None:
        self._tickers = tickers
        self._books = books
        self._currencies = currencies
        self.currency_fetches = 0

    async def fetch_tickers(self) -> dict:
        return self._tickers

    async def fetch_orderbooks(self, symbols, depth=100) -> dict:
        return {s: self._books[s] for s in symbols if s in self._books}

    async def fetch_currencies(self, use_cache=True) -> dict:
        self.currency_fetches += 1
        return self._currencies


class StubDexScreener:
    async def refresh_pools(self, pools) -> dict:
        return {}


class TestTheEngineAsksAgain:
    def _engine(self, currencies: dict, refresh: float = 0.05) -> SimulationEngine:
        config = Config()
        config.runtime.duration_seconds = 0.35
        config.runtime.poll_interval_seconds = 0.1
        config.rotation.transfer_status_refresh_seconds = refresh
        route = make_route(pool=make_pool(price_native=2.0, price_usd=2.0, reserve_base=5_000_000.0))
        tickers = {"TKN-USDT": {"buy": "2.059", "sell": "2.061"}}
        books = {"TKN-USDT": make_book(mid=2.06, size_per_level=50_000.0)}
        return SimulationEngine(
            routes=[route],
            kucoin=StubKuCoin(tickers, books, currencies),
            dexscreener=StubDexScreener(),
            config=config,
        )

    def _currencies(self, withdraw: bool, deposit: bool) -> dict:
        return {
            "TKN": CurrencyChains(
                currency="TKN",
                name="TKN",
                tokens={
                    "base": ChainToken(
                        symbol="TKN", chain_id="base", address="0xbase",
                        withdrawal_enabled=withdraw, deposit_enabled=deposit,
                    )
                },
            )
        }

    def test_a_suspension_is_noticed_and_trading_stops(self):
        engine = self._engine(self._currencies(withdraw=False, deposit=True))
        route = next(iter(engine.routes.values()))
        result = asyncio.run(engine.run())
        assert engine.kucoin.currency_fetches >= 1
        assert engine.transfer_status_changes == 1
        assert route.chain_token.withdrawal_enabled is False
        bot = engine.bots[route.route_id]
        assert bot.stats.declined_transfers_suspended >= 1
        assert result.trades == []

    def test_an_unchanged_status_lets_trading_continue(self):
        engine = self._engine(self._currencies(withdraw=True, deposit=True))
        result = asyncio.run(engine.run())
        assert engine.transfer_status_changes == 0
        assert len(result.trades) >= 1

    def test_the_refresh_respects_its_interval(self):
        engine = self._engine(self._currencies(withdraw=True, deposit=True), refresh=3_600.0)
        asyncio.run(engine.run())
        assert engine.kucoin.currency_fetches == 1

    def test_the_shipped_default_is_half_an_hour(self):
        assert Config().rotation.transfer_status_refresh_seconds == pytest.approx(1_800.0)
        assert Config.load("config.yaml").rotation.transfer_status_refresh_seconds == pytest.approx(1_800.0)
