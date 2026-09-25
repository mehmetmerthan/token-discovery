"""Record KuCoin POP-USDT public websocket feeds (level2Depth50 + match) to JSONL,
with the PancakeSwap V3 POP/USDT pool's slot0 polled once a second beside it.

Places nothing, signs nothing, needs no key.  One websocket, public endpoints only:
KuCoin REST once per 600 s (histories), BSC public RPC one HTTP request per second
(a JSON-RPC batch of eth_blockNumber + eth_call slot0).

    venv\\Scripts\\python.exe audit2/study_popbook/record_live2.py --duration 2700 \
        --output audit2/study_popbook/live_pop2.jsonl --histories audit2/study_popbook/histories_pop2.jsonl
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
logger = logging.getLogger("record_live2")

SYMBOL = "POP-USDT"
POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
RPC = "https://bsc-dataseed.binance.org"
SEL_SLOT0 = "0x3850c7bd"
SEL_TOKEN0 = "0x0dfe1681"
SEL_TOKEN1 = "0xd21220a7"
SEL_FEE = "0xddca3f43"
SEL_DECIMALS = "0x313ce567"
SEL_SYMBOL = "0x95d89b41"
SEL_LIQUIDITY = "0x1a686502"


def _word(hexdata: str, index: int) -> int:
    body = hexdata[2:] if hexdata.startswith("0x") else hexdata
    return int(body[index * 64 : (index + 1) * 64], 16)


def _signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >= (1 << (bits - 1)) else value


def _decode_string(hexdata: str) -> str:
    body = bytes.fromhex(hexdata[2:])
    if len(body) < 64:
        return body.rstrip(b"\x00").decode("utf-8", "replace")
    offset = int.from_bytes(body[:32], "big")
    length = int.from_bytes(body[offset : offset + 32], "big")
    return body[offset + 32 : offset + 32 + length].decode("utf-8", "replace")


async def rpc(session: aiohttp.ClientSession, calls: list[dict]) -> list[dict]:
    payload = [{"jsonrpc": "2.0", "id": i + 1, **c} for i, c in enumerate(calls)]
    async with session.post(RPC, json=payload, timeout=aiohttp.ClientTimeout(total=8)) as response:
        result = await response.json()
    if isinstance(result, dict):
        result = [result]
    return sorted(result, key=lambda r: r.get("id", 0))


def eth_call(to: str, data: str) -> dict:
    return {"method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}


def sqrt_to_price(sqrt_price_x96: int, dec0: int, dec1: int, pop_is_token0: bool) -> float:
    ratio = (sqrt_price_x96 / (1 << 96)) ** 2  # token1 raw per token0 raw
    if pop_is_token0:
        return ratio * 10 ** (dec0 - dec1)  # USDT per POP
    return (1.0 / ratio) * 10 ** (dec1 - dec0)


async def pool_meta(session: aiohttp.ClientSession, handle) -> dict:
    out = await rpc(session, [eth_call(POOL, SEL_TOKEN0), eth_call(POOL, SEL_TOKEN1), eth_call(POOL, SEL_FEE)])
    token0 = "0x" + out[0]["result"][-40:]
    token1 = "0x" + out[1]["result"][-40:]
    fee = _word(out[2]["result"], 0)
    await asyncio.sleep(1.0)
    out = await rpc(
        session,
        [
            eth_call(token0, SEL_DECIMALS),
            eth_call(token1, SEL_DECIMALS),
            eth_call(token0, SEL_SYMBOL),
            eth_call(token1, SEL_SYMBOL),
            eth_call(POOL, SEL_LIQUIDITY),
        ],
    )
    dec0 = _word(out[0]["result"], 0)
    dec1 = _word(out[1]["result"], 0)
    sym0 = _decode_string(out[2]["result"])
    sym1 = _decode_string(out[3]["result"])
    liquidity = _word(out[4]["result"], 0)
    meta = {
        "pool": POOL,
        "token0": token0,
        "token1": token1,
        "symbol0": sym0,
        "symbol1": sym1,
        "decimals0": dec0,
        "decimals1": dec1,
        "fee_ppm": fee,
        "liquidity": str(liquidity),
        "pop_is_token0": sym0.upper() == "POP",
    }
    handle.write(json.dumps({"recv": round(time.time(), 3), "kind": "pool_meta", "data": meta}) + "\n")
    handle.flush()
    logger.info("pool meta: %s", meta)
    return meta


async def pool_loop(session: aiohttp.ClientSession, handle, deadline: float, counters: dict, meta: dict) -> None:
    while time.time() < deadline:
        started = time.monotonic()
        try:
            out = await rpc(session, [{"method": "eth_blockNumber", "params": []}, eth_call(POOL, SEL_SLOT0)])
            block = int(out[0]["result"], 16)
            slot = out[1]["result"]
            sqrt_price = _word(slot, 0)
            tick = _signed(_word(slot, 1), 24)
            price = sqrt_to_price(sqrt_price, meta["decimals0"], meta["decimals1"], meta["pop_is_token0"])
            row = {
                "recv": round(time.time(), 3),
                "kind": "pool",
                "data": {"block": block, "sqrtPriceX96": str(sqrt_price), "tick": tick, "price": price},
            }
            handle.write(json.dumps(row) + "\n")
            counters["pool"] += 1
            if counters["pool"] == 1:
                logger.info("first pool read: block %d tick %d price %.6f USDT/POP", block, tick, price)
        except Exception as exc:  # noqa: BLE001
            counters["pool_err"] += 1
            handle.write(json.dumps({"recv": round(time.time(), 3), "kind": "pool_err", "error": str(exc)}) + "\n")
        if counters["pool"] % 60 == 0:
            handle.flush()
        elapsed = time.monotonic() - started
        await asyncio.sleep(max(0.0, 1.0 - elapsed))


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
    url = f"{server['endpoint']}?token={token}&connectId=audit2-popbook2"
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
                    handle.flush()
                else:
                    handle.write(json.dumps({"recv": round(recv, 3), "kind": "other", "body": body}) + "\n")
            elif kind in ("ack", "error"):
                handle.write(json.dumps({"recv": round(recv, 3), "kind": kind, "body": body}) + "\n")
            if (counters["depth"] + counters["match"]) % 200 == 0:
                handle.flush()


async def ws_loop(session: aiohttp.ClientSession, handle, deadline: float, counters: dict) -> None:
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


async def progress(deadline: float, counters: dict) -> None:
    while time.time() < deadline:
        await asyncio.sleep(60.0)
        logger.info("running; %.0f s left; %s", deadline - time.time(), counters)


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=2700.0)
    parser.add_argument("--output", type=str, required=True)
    parser.add_argument("--histories", type=str, required=True)
    parser.add_argument("--hist-every", type=float, default=600.0)
    args = parser.parse_args(argv)
    deadline = time.time() + args.duration
    counters = {"depth": 0, "match": 0, "reconnects": 0, "pool": 0, "pool_err": 0}
    logger.info("recording %s for %.0f s to %s", SYMBOL, args.duration, args.output)
    with open(args.output, "a", encoding="utf-8") as handle:
        async with aiohttp.ClientSession() as session:
            meta = await pool_meta(session, handle)
            await asyncio.gather(
                ws_loop(session, handle, deadline, counters),
                pool_loop(session, handle, deadline, counters, meta),
                histories_loop(session, args.histories, args.hist_every, deadline),
                progress(deadline, counters),
            )
    logger.info("done: %s", counters)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
