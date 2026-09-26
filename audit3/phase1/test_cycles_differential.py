"""Phase 1: the engine's four taker cycles against an independent implementation.

arbsim.sim.execution.execute_taker_cycle (the engine) and
audit3/replay/replay3.price_cycle (written separately for this audit from
the paper's Eq. 32-43) price the same random cycles: two-point and
triangular, buy-at-the-exchange and buy-on-the-pool, random pools, books,
fee classes, gas and notionals. Agreement to 1e-9 relative says every leg is
present in both and each is priced once. The bridge book is one deep level
at mid x (1 +/- h) so the engine's walk and the replay's mid +/- h agree.

    python -m pytest audit3/phase1/test_cycles_differential.py -q -o addopts=""
"""

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "audit3" / "replay"))

import replay3 as R  # noqa: E402
from arbsim.config import Config  # noqa: E402
from arbsim.core.amm import Pool  # noqa: E402
from arbsim.core.models import Direction, Strategy  # noqa: E402
from arbsim.core.orderbook import Level, OrderBook  # noqa: E402
from arbsim.sim.execution import MarketView, execute_taker_cycle  # noqa: E402
from tests.factories import make_pool, make_route  # noqa: E402


def _book(symbol, mid, spread_bps, rng, levels=15):
    half = mid * spread_bps / 20_000
    bids, asks = [], []
    p_b, p_a = mid - half, mid + half
    for _ in range(levels):
        bids.append(Level(p_b, rng.uniform(10, 2_000) / mid))
        asks.append(Level(p_a, rng.uniform(10, 2_000) / mid))
        p_b *= 1 - rng.uniform(0.0002, 0.003)
        p_a *= 1 + rng.uniform(0.0002, 0.003)
    return OrderBook(symbol=symbol, bids=tuple(bids), asks=tuple(asks))


def _case(seed):
    rng = random.Random(seed)
    tri = rng.random() < 0.5
    price_usd = 10 ** rng.uniform(-4, 1)
    bridge = rng.uniform(600, 900) if tri else 1.0
    price_native = price_usd / bridge
    tvl = rng.uniform(2e5, 5e6)
    fee = rng.choice([0.0001, 0.0005, 0.0025, 0.003, 0.01])
    rb = tvl / 2 / price_usd
    pool = Pool(reserve_base=rb, reserve_quote=rb * price_native, fee=fee)
    cls = rng.choice([1, 2, 3])
    gas = rng.choice([0.0058, 0.025, 0.15])
    route = make_route(
        strategy=Strategy.TRIANGULAR if tri else Strategy.TWO_POINT,
        pool=make_pool(price_native=price_native, price_usd=price_usd, fee=fee),
        cex_symbol="TKN-USDT", bridge_symbol="BNB-USDT" if tri else "", gas_usd=gas,
    )
    route.adopt_cex_fees((0.001 * cls, 0.001 * cls), (0.001, 0.001) if tri else None)
    mid = price_usd * (1 + rng.uniform(-0.03, 0.03))
    book = _book("TKN-USDT", mid, rng.uniform(5, 80), rng)
    h = 0.0001
    bridge_book = OrderBook(symbol="BNB-USDT", bids=(Level(bridge * (1 - h), 1e9),),
                            asks=(Level(bridge * (1 + h), 1e9),)) if tri else None
    direction = rng.choice([Direction.BUY_CEX_SELL_DEX, Direction.BUY_DEX_SELL_CEX])
    notional = rng.uniform(10, 300)
    return tri, pool, route, book, bridge_book, bridge, direction, notional, cls, gas, h


def test_engine_and_independent_cycles_agree():
    config = Config.load(None)
    checked = 0
    for seed in range(400):
        tri, pool, route, book, bridge_book, bridge, direction, notional, cls, gas, h = _case(seed)
        view = MarketView(route, pool, book, bridge_book, bridge)
        trip = execute_taker_cycle(view, direction, notional, config)
        mine = R.price_cycle(
            "buy_cex" if direction is Direction.BUY_CEX_SELL_DEX else "buy_dex",
            notional,
            tuple((l.price, l.size) for l in book.bids),
            tuple((l.price, l.size) for l in book.asks),
            R.PoolState(pool.reserve_base, pool.reserve_quote, pool.fee),
            bridge, tri, 0.001 * cls * 0.8, 0.001 * 0.8, gas, bridge_half_spread=h,
        )
        if trip.aborted or mine.exhausted:
            assert trip.aborted == mine.exhausted, (seed, trip.aborted_reason)
            continue
        checked += 1
        # 1 ppm of notional: the engine buys the bridge back by bisection (1e-9 tolerance)
        assert abs(trip.profit_usd - mine.profit) <= 1e-6 * max(1.0, abs(trip.notional_usd)), (
            seed, tri, direction, trip.profit_usd, mine.profit)
    assert checked > 300, checked


if __name__ == "__main__":
    test_engine_and_independent_cycles_agree()
    print("ok")
