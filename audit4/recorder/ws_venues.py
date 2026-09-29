"""Public websocket order books for Gate, OKX, Bybit, HTX, BingX and MEXC.

Each adapter keeps ``latest[symbol] = (venue_ts_ms, bids, asks, received)``
current, like the recorder's KuCoin client, so hundreds of markets can be
sampled at 1 s without spending REST budget. Snapshot channels are used
wherever the venue offers one; Bybit's 50-level channel sends a snapshot
then deltas, which are applied here. No key, no private channel, nothing
is sent but subscriptions and pings.

audit4 changes: books of a dropped connection are forgotten (not replayed as
current); Bybit's delta book is rebuilt from the next snapshot after a drop;
BingX's venue timestamp is read from 'timestamp'; quiet Gate books are seeded
once by REST after subscribing.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import time
import uuid

import aiohttp

log = logging.getLogger("record.ws")
LEVELS = 20


def _levels(rows, price_i=0, size_i=1):
    out = []
    for r in rows or []:
        try:
            p, s = float(r[price_i]), float(r[size_i])
        except (TypeError, ValueError, IndexError):
            continue
        if s > 0:
            out.append((p, s))
    return out


# -- minimal protobuf reader for MEXC's PushDataV3ApiWrapper ------------------
def _varint(buf: bytes, i: int):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes):
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 1:
            v, i = buf[i:i + 8], i + 8
        elif wt == 2:
            n, i = _varint(buf, i)
            v, i = buf[i:i + n], i + n
        elif wt == 5:
            v, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"wire type {wt}")
        yield f, wt, v


def _pb_depth(body: bytes):
    """PublicLimitDepthsV3Api: repeated item asks = 1, bids = 2; item: price = 1, quantity = 2."""
    asks, bids = [], []
    for f, wt, v in _fields(body):
        if wt != 2 or f not in (1, 2):
            continue
        price = qty = None
        for g, wt2, w in _fields(v):
            if wt2 == 2 and g == 1:
                price = float(w.decode())
            elif wt2 == 2 and g == 2:
                qty = float(w.decode())
        if price is not None and qty and qty > 0:
            (asks if f == 1 else bids).append((price, qty))
    return bids, asks


def parse_mexc(frame: bytes):
    symbol, ts, body = None, 0, None
    for f, wt, v in _fields(frame):
        if f == 3 and wt == 2:
            symbol = v.decode()
        elif f == 6 and wt == 0:
            ts = v
        elif f == 5 and wt == 0 and not ts:
            ts = v
        elif f == 303 and wt == 2:
            body = v
    if symbol is None or body is None:
        return None
    bids, asks = _pb_depth(body)
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    return symbol, int(ts), bids, asks


# -- venue adapters -----------------------------------------------------------
class Adapter:
    name = ""
    url = ""
    per_connection = 50
    ping_every = 20.0
    binary_gzip = False

    def subscribe(self, symbols):  # -> list of messages to send (dict or str)
        raise NotImplementedError

    def ping(self):
        return None

    def parse(self, msg):  # -> (symbol, ts_ms, bids, asks) | ("reply", payload) | None
        raise NotImplementedError


class Gate(Adapter):
    name, url, per_connection = "gate", "wss://api.gateio.ws/ws/v4/", 100

    def subscribe(self, symbols):
        return [{"time": int(time.time()), "channel": "spot.order_book", "event": "subscribe",
                 "payload": [s, "20", "100ms"]} for s in symbols]

    def ping(self):
        return {"time": int(time.time()), "channel": "spot.ping"}

    def parse(self, msg):
        if msg.get("channel") != "spot.order_book" or msg.get("event") != "update":
            return None
        r = msg.get("result") or {}
        return r.get("s"), int(r.get("t") or 0), _levels(r.get("bids")), _levels(r.get("asks"))


class Okx(Adapter):
    name, url, per_connection = "okx", "wss://ws.okx.com:8443/ws/v5/public", 100

    def subscribe(self, symbols):
        return [{"op": "subscribe", "args": [{"channel": "books5", "instId": s} for s in symbols[i:i + 20]]}
                for i in range(0, len(symbols), 20)]

    def ping(self):
        return "ping"

    def parse(self, msg):
        arg = msg.get("arg") or {}
        if arg.get("channel") != "books5" or not msg.get("data"):
            return None
        d = msg["data"][0]
        return arg.get("instId"), int(d.get("ts") or 0), _levels(d.get("bids")), _levels(d.get("asks"))


class Bybit(Adapter):
    name, url, per_connection = "bybit", "wss://stream.bybit.com/v5/public/spot", 100

    def __init__(self):
        self.books: dict = {}

    def subscribe(self, symbols):
        return [{"op": "subscribe", "req_id": uuid.uuid4().hex[:8],
                 "args": [f"orderbook.50.{s}" for s in symbols[i:i + 10]]}
                for i in range(0, len(symbols), 10)]

    def ping(self):
        return {"op": "ping"}

    def parse(self, msg):
        topic = msg.get("topic") or ""
        if not topic.startswith("orderbook."):
            return None
        d = msg.get("data") or {}
        sym = d.get("s")
        if msg.get("type") == "snapshot" or sym not in self.books:
            if msg.get("type") != "snapshot":
                return None
            self.books[sym] = ({p: s for p, s in _levels(d.get("b"))}, {p: s for p, s in _levels(d.get("a"))})
        else:
            bids, asks = self.books[sym]
            for side, rows in ((bids, d.get("b")), (asks, d.get("a"))):
                for r in rows or []:
                    p, s = float(r[0]), float(r[1])
                    if s <= 0:
                        side.pop(p, None)
                    else:
                        side[p] = s
        bids, asks = self.books[sym]
        return (sym, int(msg.get("ts") or 0), sorted(bids.items(), key=lambda x: -x[0])[:LEVELS],
                sorted(asks.items(), key=lambda x: x[0])[:LEVELS])


class Htx(Adapter):
    name, url, per_connection, binary_gzip = "htx", "wss://api.huobi.pro/ws", 100, True

    def subscribe(self, symbols):
        return [{"sub": f"market.{s}.mbp.refresh.20", "id": s} for s in symbols]

    def parse(self, msg):
        if "ping" in msg:
            return ("reply", {"pong": msg["ping"]})
        ch = msg.get("ch") or ""
        if ".mbp.refresh." not in ch:
            return None
        t = msg.get("tick") or {}
        return ch.split(".")[1], int(msg.get("ts") or 0), _levels(t.get("bids")), _levels(t.get("asks"))


class Bingx(Adapter):
    name, url, per_connection, binary_gzip = "bingx", "wss://open-api-ws.bingx.com/market", 100, True

    def subscribe(self, symbols):
        return [{"id": uuid.uuid4().hex[:12], "reqType": "sub", "dataType": f"{s}@depth20"} for s in symbols]

    def parse(self, msg):
        if msg == "Ping" or (isinstance(msg, dict) and msg.get("ping")):
            return ("reply", "Pong")
        if not isinstance(msg, dict):
            return None
        dt = msg.get("dataType") or ""
        if not dt.endswith("@depth20") or not msg.get("data"):
            return None
        d = msg["data"]
        asks = sorted(_levels(d.get("asks")), key=lambda x: x[0])
        ts = msg.get("ts") or d.get("ts") or msg.get("timestamp") or d.get("timestamp") or 0
        return dt.split("@")[0], int(ts), _levels(d.get("bids")), asks


class Mexc(Adapter):
    name, url, per_connection = "mexc", "wss://wbs-api.mexc.com/ws", 25

    def subscribe(self, symbols):
        return [{"method": "SUBSCRIPTION",
                 "params": [f"spot@public.limit.depth.v3.api.pb@{s}@20" for s in symbols]}]

    def ping(self):
        return {"method": "PING"}

    def parse(self, msg):
        return None  # binary frames are parsed by parse_mexc


ADAPTERS = {"gate": Gate, "okx": Okx, "bybit": Bybit, "htx": Htx, "bingx": Bingx, "mexc": Mexc}


class WsBooks:
    """One venue's books over as many public connections as its per-connection cap needs."""

    def __init__(self, session: aiohttp.ClientSession, venue: str, symbols: list[str]) -> None:
        self.session = session
        self.venue = venue
        self.symbols = sorted(set(symbols))
        self.latest: dict = {}
        self.errors = 0  # reconnects, for the recorder's status line
        self.messages = 0
        self.seeded = 0

    async def run(self, stop: asyncio.Event) -> None:
        cls = ADAPTERS[self.venue]
        per = cls.per_connection
        groups = [self.symbols[i:i + per] for i in range(0, len(self.symbols), per)]
        await asyncio.gather(*(self._connection(cls(), g, stop) for g in groups))

    async def _connection(self, adapter: Adapter, symbols: list[str], stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                async with self.session.ws_connect(adapter.url, heartbeat=None, max_msg_size=0,
                                                   timeout=aiohttp.ClientWSTimeout(ws_close=10)) as ws:
                    for m in adapter.subscribe(symbols):
                        await (ws.send_str(m) if isinstance(m, str) else ws.send_json(m))
                        await asyncio.sleep(0.05)
                    last_ping = time.time()
                    last_frame = time.time()
                    backoff = 1.0
                    if self.venue == "gate":
                        asyncio.create_task(self._seed_gate(symbols, time.time()))
                    while not stop.is_set():
                        ping = adapter.ping()
                        if ping is not None and time.time() - last_ping > adapter.ping_every:
                            await (ws.send_str(ping) if isinstance(ping, str) else ws.send_json(ping))
                            last_ping = time.time()
                        try:
                            msg = await ws.receive(timeout=5)
                        except asyncio.TimeoutError:
                            # a feed that sends nothing, not even a pong, for 30 s is dead
                            if time.time() - last_frame > 30:
                                raise RuntimeError(f"{self.venue} feed silent for 30 s")
                            continue
                        last_frame = time.time()
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            if self.venue == "mexc":
                                try:
                                    parsed = parse_mexc(msg.data)
                                except Exception:  # noqa: BLE001
                                    parsed = None
                            else:
                                text = gzip.decompress(msg.data).decode() if adapter.binary_gzip else msg.data.decode()
                                parsed = adapter.parse(json.loads(text) if text[:1] in "{[" else text)
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            data = msg.data
                            if data in ("pong", "Pong"):
                                continue
                            parsed = adapter.parse(json.loads(data) if data[:1] in "{[" else data)
                        else:
                            raise RuntimeError(f"{self.venue} ws {msg.type}")
                        if parsed is None:
                            continue
                        if parsed[0] == "reply":
                            payload = parsed[1]
                            await (ws.send_str(payload) if isinstance(payload, str) else ws.send_json(payload))
                            continue
                        sym, ts, bids, asks = parsed
                        if sym and bids and asks:
                            self.latest[sym] = (ts, bids[:LEVELS], asks[:LEVELS], time.time())
                            self.messages += 1
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                log.warning("%s ws dropped: %r", self.venue, exc)
            # audit4: a book not refreshed since the drop is not current; forget it so
            # rows are skipped until the venue sends it again (the audit3 recorder kept it)
            for s in symbols:
                self.latest.pop(s, None)
            if hasattr(adapter, "books"):
                adapter.books = {}
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2)

    async def _seed_gate(self, symbols, since: float) -> None:
        """Gate pushes spot.order_book only on change: a quiet market has no book
        after subscribing. Seed it once by REST (<= 2 req/s), never over a push."""
        await asyncio.sleep(20.0)
        for s in symbols:
            cur = self.latest.get(s)
            if cur is not None and cur[3] >= since:
                continue
            try:
                async with self.session.get("https://api.gateio.ws/api/v4/spot/order_book",
                                            params={"currency_pair": s, "limit": LEVELS, "with_id": "true"},
                                            timeout=aiohttp.ClientTimeout(total=10)) as r:
                    j = await r.json(content_type=None)
                cur = self.latest.get(s)
                if (cur is None or cur[3] < since) and isinstance(j, dict):
                    bids, asks = _levels(j.get("bids")), _levels(j.get("asks"))
                    if bids and asks:
                        self.latest[s] = (int(j.get("current") or 0), bids[:LEVELS], asks[:LEVELS], time.time())
                        self.seeded += 1
            except Exception as exc:  # noqa: BLE001
                log.debug("gate seed %s failed: %r", s, exc)
            await asyncio.sleep(0.5)
