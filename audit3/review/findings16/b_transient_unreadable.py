"""New defect: one transient RPC failure makes a pool "unreadable" for the rest of the run.

(a) engine.py:487-495 adds a route to unreadable_pool_routes whenever read_prices() has no answer for it
    -- read_prices() drops transport failures (evm_rpc.py:821-825) exactly like structural ones -- and
    engine.py:574-576 removes every such route from evaluation for good; nothing ever clears the set.
(b) EvmRpcClient.identity() caches a pool as unidentifiable on *any* RpcError, including
    RpcUnavailable (all endpoints rate-limited or timed out), evm_rpc.py:719-722, and never retries.
The report then files the route under "Uniswap V4 ... Curve ..." (render.py:162-169) and, if the token
has no other confirmed route, under "EXCLUDED: pool cannot be read on chain" with score 0.
Offline: fakes only.
"""
from __future__ import annotations

import asyncio
import collections
import time

from harness import (FakeDex, FakeKucoin, FakeRpc, book, chain_price, engine_config, two_point_route)
from arbsim.cli import _confirmation_stats
from arbsim.exchanges.evm_rpc import EvmRpcClient, RpcReverted, RpcUnavailable
from arbsim.report.aggregate import summarise
from arbsim.report.render import render_summary
from arbsim.sim.engine import SimulationEngine, SimulationResult


async def engine_case() -> None:
    routes = [two_point_route(0), two_point_route(1)]
    kucoin, dex, rpc = FakeKucoin(), FakeDex(), FakeRpc()
    config = engine_config(24)
    engine = SimulationEngine(routes, kucoin, dex, config, rpc=rpc)
    calls = collections.Counter()
    for rid, bot in engine.bots.items():
        original = bot.evaluate

        def counted(*a, _o=original, _r=rid, **k):
            calls[_r] += 1
            return _o(*a, **k)

        bot.evaluate = counted
    key0 = f"bsc:{routes[0].pool.pair_address.lower()}"
    rpc.fail_next.add(key0)  # one transient failure, first tick only
    reports = []
    started = time.time()
    for tick in range(20):
        for i, route in enumerate(routes):
            cex_bid = 2.0 * (1 + (150 + 40 * tick % 90) / 1e4) if i == 0 else 2.0 * 1.0160
            kucoin.tickers[route.cex_symbol] = {"buy": str(cex_bid), "sell": str(cex_bid * 1.001)}
            kucoin.books[route.cex_symbol] = book(route.cex_symbol, cex_bid, cex_bid * 1.001, 20_000.0, tick + 1)
            rpc.prices[f"bsc:{route.pool.pair_address.lower()}"] = chain_price(route, 2.0 * (1 - 0.0005 * (tick % 3)))
        reports.append(await engine._tick(tick))
        for route in routes:  # feed refresh restores the feed snapshot (moving, so repeat guards pass)
            fresh = two_point_route(int(route.token_symbol[1:]), price=2.0 * (1 - 0.0005 * (tick % 3)))
            route.pool = fresh.pool
    print("== (a) engine: route T00 hit one transient read failure on tick 0; the node answered on ticks 1-19")
    print(f"rpc failures {rpc.failure_count}; unreadable set: {sorted(r.split('|')[0] for r in engine.unreadable_pool_routes)}")
    for rid in sorted(calls, key=lambda r: r):
        print(f"  {rid.split('|')[0]}: evaluated {calls[rid]} times; trades {len(engine.bots[rid].trades)}")
    for rid in engine.bots:
        if rid not in calls:
            print(f"  {rid.split('|')[0]}: evaluated 0 times; trades {len(engine.bots[rid].trades)}")
    result = SimulationResult(bots=engine.bots, ticks=reports, started_at=started, ended_at=time.time(), config=config)
    summary = summarise(result, config, {})
    summary.confirmation = _confirmation_stats(config, engine, rpc)
    text = render_summary(summary)
    for line in text.splitlines():
        if "could not be read" in line or "Uniswap V4" in line or "Curve exposes" in line or "EXCLUDED" in line \
                or "cannot be read" in line or "rpc requests" in line:
            print("  report:", line.strip())


async def identity_case() -> None:
    client = EvmRpcClient()
    state = {"fail": True, "calls": 0}
    token0 = "0x" + "11" * 20
    token1 = "0x" + "22" * 20

    async def fake_call(chain, to, data, block_tag="latest"):
        state["calls"] += 1
        if state["fail"]:
            raise RpcUnavailable("all endpoints failed for bsc: 429; 429")
        word = lambda v: "0x" + format(v, "064x")  # noqa: E731
        if data == "0x0dfe1681":
            return "0x" + token0[2:].rjust(64, "0")
        if data == "0xd21220a7":
            return "0x" + token1[2:].rjust(64, "0")
        if data == "0x0902f1ac":
            return "0x" + format(10**24, "064x") + format(2 * 10**24, "064x") + format(1, "064x")
        if data == "0x313ce567":
            return word(18)
        raise RpcReverted("execution reverted")  # a plain V2 pair has no stable()/factory()

    client.call = fake_call
    first = await client.identity("bsc", "0x" + "ab" * 20)
    calls_after_first = state["calls"]
    state["fail"] = False
    second = await client.identity("bsc", "0x" + "ab" * 20)
    print("\n== (b) EvmRpcClient.identity after one RpcUnavailable")
    print(f"first identity -> {first}; second identity (node healthy now) -> {second}; "
          f"eth_calls made by the second attempt: {state['calls'] - calls_after_first}")
    fresh = EvmRpcClient()
    fresh.call = fake_call
    print(f"a fresh client with the healthy node -> kind={(await fresh.identity('bsc', '0x' + 'ab' * 20)).kind}")


if __name__ == "__main__":
    asyncio.run(engine_case())
    asyncio.run(identity_case())
