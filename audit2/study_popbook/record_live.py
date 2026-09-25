"""Record KuCoin POP-USDT public websocket feeds (level2Depth50 + match) to JSONL.

Places nothing, signs nothing, needs no key.  One websocket, public endpoints only.
Also fetches GET /api/v1/market/histories?symbol=POP-USDT every --hist-every seconds
(Part C) and appends the raw responses to a second JSONL.

    venv\\Scripts\\python.exe audit2/study_popbook/record_live.py --duration 2400 \
        --output audit2/study_popbook/live_pop.jsonl --histories audit2/study_popbook/histories_pop.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time

import aiohttp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("record_live")

SYMBOL = "POP-USDT"


async def histories_loop(session: aiohttp.ClientSession, path: str, every: float, deadline: float) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        while time.time() < deadline:
            try:
                async with session.get(
                    "https://api.kucoin.com/api/v1/market/histories", params={"symbol": SYMBOL}
                ) as response:
                    payload = await response.json()
                handle.write(json.dumps({"recv": round(time.time(), 3), "payload": payload}) + "\n")
                handle.flush()
                rows = payload.get("data") or []
                logger.info("histories: %d rows, newest %s", len(rows), rows[0].get("time") if rows else None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("histories fetch failed: %s", exc)
            await asyncio.sleep(every)


async def ws_once(session: aiohttp.ClientSession, handle, deadline: float, counters: dict) -> None:
    async with session.post("https://api.kucoin.com/api/v1/bullet-public") as response:
        payload = await response.json()
    server = payload["data"]["instanceServers"][0]
    token = payload["data"]["token"]
    ping_every = float(server.get("pingInterval", 18_000)) / 1000.0
    url = f"{server['endpoint']}?token={token}&connectId=audit2-popbook"
    async with session.ws_connect(url, heartbeat=None) as ws:
        welcome = await ws.receive_json()
        handle.write(json.dumps({"recv": round(time.time(), 3), "kind": "welcome", "body": welcome}) + "\n")
        await ws.send_json(
            {"id": "d1", "type": "subscribe", "topic": f"/spotMarket/level2Depth50:{SYMBOL}", "response": True}
        )
        await ws.send_json({"id": "m1", "type": "subscribe", "topic": f"/market/match:{SYMBOL}", "response": True})
        last_ping = time.monotonic()
        while time.time() < deadline:
            if time.monotonic() - last_ping > ping_every * 0.8:
                await ws.send_json({"id": str(int(time.time() * 1000)), "type": "ping"})
                last_ping = time.monotonic()
            # Short receive timeout: the book can be silent for longer than the
            # ping interval, and the ping must go out regardless (first attempt
            # blocked on receive and KuCoin closed the socket after 20 s).
            try:
                message = await ws.receive(timeout=1.0)
            except asyncio.TimeoutError:
                continue
            if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                raise ConnectionError("socket closed")
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            recv = time.time()
            body = json.loads(message.data)
            kind = body.get("type")
            if kind == "message":
                topic = body.get("topic", "")
                if topic.startswith("/spotMarket/level2Depth50"):
                    counters["depth"] += 1
                    handle.write(json.dumps({"recv": round(recv, 3), "kind": "depth", "data": body["data"]}) + "\n")
                elif topic.startswith("/market/match"):
                    counters["match"] += 1
                    handle.write(json.dumps({"recv": round(recv, 3), "kind": "match", "data": body["data"]}) + "\n")
                else:
                    handle.write(json.dumps({"recv": round(recv, 3), "kind": "other", "body": body}) + "\n")
            elif kind in ("ack", "error"):
                handle.write(json.dumps({"recv": round(recv, 3), "kind": kind, "body": body}) + "\n")
            # pong and the rest are dropped
            if (counters["depth"] + counters["match"]) % 500 == 0:
                handle.flush()


async def ws_loop(session: aiohttp.ClientSession, path: str, deadline: float) -> dict:
    counters = {"depth": 0, "match": 0, "reconnects": 0}
    with open(path, "a", encoding="utf-8") as handle:
        while time.time() < deadline:
            try:
                await ws_once(session, handle, deadline, counters)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                counters["reconnects"] += 1
                logger.warning("feed dropped (%s); reconnecting", exc)
                handle.write(json.dumps({"recv": round(time.time(), 3), "kind": "reconnect", "error": str(exc)}) + "\n")
                handle.flush()
                await asyncio.sleep(2.0)
            handle.flush()
    return counters


async def progress(deadline: float, path: str) -> None:
    while time.time() < deadline:
        await asyncio.sleep(60.0)
        logger.info("running; %.0f s left", deadline - time.time())


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=2400.0)
    parser.add_argument("--output", type=str, required=True)
    parser.add_argument("--histories", type=str, required=True)
    parser.add_argument("--hist-every", type=float, default=600.0)
    args = parser.parse_args(argv)
    deadline = time.time() + args.duration
    logger.info("recording %s for %.0f s to %s", SYMBOL, args.duration, args.output)
    async with aiohttp.ClientSession() as session:
        counters, _, _ = await asyncio.gather(
            ws_loop(session, args.output, deadline),
            histories_loop(session, args.histories, args.hist_every, deadline),
            progress(deadline, args.output),
        )
    logger.info("done: %s", counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
