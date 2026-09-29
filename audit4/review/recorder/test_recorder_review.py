"""Offline tests that pin down recorder defects found in the audit4 review (no network except localhost).

    venv/Scripts/python.exe -m pytest audit4/review/recorder/test_recorder_review.py -q

Each test PASSES when the defect is present (it documents current behaviour); the fix list in README.md says
what a fixed copy should do instead.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "recorder"))

import record  # noqa: E402
import ws_venues  # noqa: E402


class FakeChain:
    def __init__(self, name):
        self.name = name
        self.calls = 0

    async def multicall(self, calls):
        self.calls += 1
        return [(True, b"\x00" * 64) for _ in calls]


def test_v4_pool_on_a_chain_without_stateview_kills_the_whole_chain_read():
    """A V4 spec on Base: PoolReader.read raises KeyError before any call, so every route on the chain
    (not just the V4 one) loses every row (the main loop treats the exception as a failed chain read)."""
    chain = FakeChain("base")
    spec_v4 = {"pool": "0x" + "ab" * 32, "v4_currency0": "0x" + "00" * 20, "v4_currency1": "0x" + "11" * 20,
               "v4_decimals0": 18, "v4_decimals1": 18, "chain": "base"}
    rd = record.PoolReader(chain, [spec_v4])
    rd.meta[spec_v4["pool"]] = {"token0": spec_v4["v4_currency0"], "token1": spec_v4["v4_currency1"],
                                "kind": "v4", "d0": 18, "d1": 18}
    rd.meta["0x" + "22" * 20] = {"token0": "0x" + "33" * 20, "token1": "0x" + "44" * 20, "kind": "v2", "d0": 18, "d1": 18}
    with pytest.raises(KeyError):
        asyncio.run(rd.read())
    assert chain.calls == 0


def test_bingx_venue_timestamp_is_dropped():
    """BingX depth pushes carry 'timestamp' (live probe 2026-09-29: keys code, data, dataType, success,
    timestamp); the adapter reads 'ts', so book_ts is 0 on every BingX row."""
    msg = {"code": 0, "dataType": "NST-USDT@depth20", "success": True, "timestamp": 1790635131495,
           "data": {"bids": [["1.479", "9.8"]], "asks": [["1.485", "9.8"], ["1.483", "9.7"]], "lastUpdateId": 1}}
    sym, ts, bids, asks = ws_venues.Bingx().parse(msg)
    assert sym == "NST-USDT" and ts == 0
    assert asks[0][0] == 1.483  # descending asks are re-sorted: fine


def test_okx_books_are_five_levels():
    assert ws_venues.Okx().subscribe(["A-USDT"])[0]["args"][0]["channel"] == "books5"


def test_build_row_uses_the_spec_fee_not_the_pool_fee():
    spec = {"route_id": "r", "token": "T", "venue": "kucoin", "symbol": "T-USDT", "chain": "base",
            "strategy": "triangular", "base_address": "0x" + "aa" * 20, "quote_usd": "bridge",
            "fee_bps": 30.0, "tvl_usd": 1e6, "cex_taker_fee_bps": 10.0, "bridge_taker_fee_bps": 10.0}
    meta = {"token0": "0x" + "aa" * 20, "token1": "0x" + "bb" * 20, "kind": "v3", "d0": 18, "d1": 18}
    st = {"p1_per_0": 0.001, "liquidity": 1, "r0": None, "r1": None}
    book = (0, [(2.0, 100.0)], [(2.01, 100.0)], time.time())
    bridge = (0, [(2000.0, 1.0)], [(2000.2, 1.0)], time.time())
    row = record.build_row(spec, meta, st, book, bridge, 0.01, 1, time.time())
    # nothing in the row says what the pool charges: the replay uses the spec's 30 bps
    assert row["dex_fee_bps"] == 30.0
    # and the bridge book's age is not recorded at all
    assert "bridge_got_at" not in row and "bridge_ts" not in row


async def _silent_server_run(seconds: float):
    from aiohttp import web

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive()  # the subscription
        await ws.send_str(json.dumps({"arg": {"channel": "books5", "instId": "X-USDT"},
                                      "data": [{"ts": str(int(time.time() * 1000)),
                                                "bids": [["1.0", "5", "0", "1"]], "asks": [["1.1", "5", "0", "1"]]}]}))
        await asyncio.sleep(3600)  # silent, never closes: a half-open or muted feed
        return ws

    app = web.Application()
    app.router.add_get("/ws", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 18765)
    await site.start()

    class LocalOkx(ws_venues.Okx):
        url = "ws://127.0.0.1:18765/ws"

    ws_venues.ADAPTERS["okx"] = LocalOkx
    import aiohttp
    stop = asyncio.Event()
    try:
        async with aiohttp.ClientSession() as s:
            wb = ws_venues.WsBooks(s, "okx", ["X-USDT"])
            task = asyncio.create_task(wb.run(stop))
            await asyncio.sleep(seconds)
            stop.set()
            got = wb.latest.get("X-USDT")
            errors = wb.errors
            task.cancel()
    finally:
        ws_venues.ADAPTERS["okx"] = ws_venues.Okx
        await runner.cleanup()
    return got, errors


def test_a_silent_feed_is_never_detected():
    """The venue sends one book, then nothing (no close). After 25 s the recorder still holds the first
    book, has not reconnected (errors == 0) and would keep writing it into every row."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    got, errors = asyncio.run(_silent_server_run(25.0))
    assert got is not None
    assert errors == 0
    assert time.time() - got[3] > 20
