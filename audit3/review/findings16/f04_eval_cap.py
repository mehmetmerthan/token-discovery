"""Finding 4: the engine prices only the 24 routes with the largest *feed* edge per tick.

Part 1 (evidence, read only): audit2/engine_run ticks and per-route counters give a lower bound on
flagged route-ticks that were never priced.
Part 2 (mechanism, synthetic, offline): 30 flagged routes; the 24 with the largest feed edge are
phantoms (the chain has already moved), the 6 with the smallest feed edge are real. With the cap the
real ones are never evaluated and nothing trades; without it they trade.
"""
from __future__ import annotations

import asyncio
import collections
import json
import time

from harness import (ROOT, FakeDex, FakeKucoin, FakeRpc, book, chain_price, engine_config,
                     two_point_route)
from arbsim.sim.engine import SimulationEngine


def part1() -> None:
    run = ROOT / "audit2" / "engine_run"
    ticks = [json.loads(l) for l in open(run / "ticks.jsonl", encoding="utf-8") if l.strip()]
    evaluated = collections.Counter(t["routes_evaluated"] for t in ticks)
    print("== Part 1: audit2/engine_run (2 h, 1,199 ticks)")
    print(f"routes_evaluated per tick: {dict(evaluated)}")
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    routes = {r["route_id"]: r for tok in report["tokens"] for r in tok["all_routes"]}
    lower = upper = 0
    readable = 0
    for r in routes.values():
        if not r.get("chain_confirmed_cycles"):
            continue  # unreadable routes are blocked from slots after their first failed read
        readable += 1
        rejections = (r["rejected_stale_repeat"] + r["rejected_reference_mismatch"] + r["rejected_implausible_edge"]
                      + r["rejected_stale_pool"] + r["rejected_turnover"])
        # no_gap_cycles counts both screens with no gap and evaluations with nothing marketable
        lower += max(0, r["ticks"] - r["no_gap_cycles"] - rejections)
        upper += max(0, r["ticks"] - max(0, r["no_gap_cycles"] - r["chain_confirmed_cycles"]) - rejections)
    slots = sum(t["routes_evaluated"] for t in ticks)
    print(f"readable routes {readable}; flagged route-ticks >= {lower:,} (<= {upper:,}); slots used {slots:,}")
    print(f"=> at least {lower - slots:,} flagged route-ticks were never priced "
          f"({(lower - slots) / lower:.0%} of the lower bound); nothing in the report counts them")


async def run_ticks(max_evaluations: int, ticks: int) -> tuple[collections.Counter, int, float]:
    routes = [two_point_route(i) for i in range(30)]
    kucoin, dex, rpc = FakeKucoin(), FakeDex(), FakeRpc()
    engine = SimulationEngine(routes, kucoin, dex, engine_config(max_evaluations), rpc=rpc)
    calls: collections.Counter = collections.Counter()
    for route_id, bot in engine.bots.items():
        original = bot.evaluate

        def counted(*args, _orig=original, _rid=route_id, **kwargs):
            calls[_rid] += 1
            return _orig(*args, **kwargs)

        bot.evaluate = counted
    trades = 0
    profit = 0.0
    for tick in range(ticks):
        for i, route in enumerate(routes):
            feed = route.pool.price_native  # the feed keeps the old price (stale)
            if i < 6:   # real edge: CEX bid 150-200 bps over a pool the chain agrees with
                cex_bid = 2.0 * (1 + (150 + 10 * i) / 1e4)
                chain = 2.0
            else:       # phantom: feed says 250-480 bps, the chain has already moved up to the CEX
                cex_bid = 2.0 * (1 + (250 + 10 * i) / 1e4)
                chain = cex_bid * 1.0005
            symbol = route.cex_symbol
            kucoin.tickers[symbol] = {"buy": str(cex_bid), "sell": str(cex_bid * 1.001)}
            kucoin.books[symbol] = book(symbol, cex_bid, cex_bid * 1.001, 20_000.0, sequence=tick + 1)
            rpc.prices[f"bsc:{route.pool.pair_address.lower()}"] = chain_price(route, chain)
            route.pool.fetched_at = time.time()
            assert feed == 2.0
        report = await engine._tick(tick)
        trades += report.trades
        profit += report.trade_profit_usd
        for route in routes:  # the next tier-1 refresh would restore the (stale) feed snapshot
            if route.pool.is_chain_priced:
                pass
        # emulate the feed refresh: put back the stale feed pool for every route
        for route in routes:
            fresh = two_point_route(int(route.token_symbol[1:]))
            route.pool = fresh.pool
    return calls, trades, profit, engine


def part2() -> None:
    from arbsim.report.aggregate import summarise
    from arbsim.sim.engine import SimulationResult

    print("\n== Part 2: synthetic engine, 30 flagged routes, 12 ticks")
    for cap in (24, 30):
        calls, trades, profit, engine = asyncio.run(run_ticks(cap, 12))
        real = sum(calls[r] for r in calls if r.startswith(tuple(f"T{i:02d}|" for i in range(6))))
        phantom = sum(calls.values()) - real
        print(f"cap {cap:2d}: evaluations of the 6 real routes {real:3d}, of the 24 phantom routes {phantom:3d}; "
              f"trades {trades}, gross ${profit:.2f}")
        if cap == 24:
            # New defect N12: the structural columns come from the feed-priced screen, so a phantom route
            # the chain contradicted on every one of its evaluations still shows a wide edge and ranks.
            result = SimulationResult(bots=engine.bots, ticks=[], started_at=time.time() - 72.0,
                                      ended_at=time.time(), config=engine.config)
            summary = summarise(result, engine.config, {})
            top = summary.ranked()[:3]
            for token in top:
                route = token.routes[0]
                print(f"  report for {token.token}: EDGE p90 {route.edge_p90_bps:.0f} bps, B/EVEN {route.breakeven_bps:.0f}, "
                      f"OPP% {route.opportunity_rate:.0%}, chain-confirmed evaluations {route.chain_confirmed_cycles}, "
                      f"trades {route.trades}, viable {token.is_viable}, SUST$/HR ${token.sustainable_usd_per_hour:.2f}")


if __name__ == "__main__":
    part1()
    part2()
