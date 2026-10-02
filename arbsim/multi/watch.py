"""Watched venues: MEXC and Gate books on the same BSC pools, read-only.

Version 1 trades KuCoin; the plan watches MEXC and Gate from the start so the
list shows what porting each would add.  A watched route (built by
``UniverseBuilder.build_watched``) is decided and paper-traded exactly as a
KuCoin route, on its own venue's book and fee; it is never traded.

The books come from each venue's public websocket.  The adapters are the
audit's recorder's (``audit4/recorder/ws_venues.py``, reviewed in audit 4),
kept to the two venues: MEXC's protobuf depth snapshots, Gate's
``spot.order_book`` snapshots seeded once by REST for a quiet market; a
connection silent for 30 s is dead and its books are forgotten.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp

from ..core.orderbook import OrderBook

logger = logging.getLogger(__name__)

LEVELS = 20
SILENT_AFTER_S = 30.0


# -- MEXC's protobuf depth -------------------------------------------------------------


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
    """PublicLimitDepthsV3Api: repeated asks = 1, bids = 2; item: price = 1, quantity = 2."""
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
    """(symbol, venue ms, bids, asks) from a MEXC push, or None."""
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


def _levels(rows):
    out = []
    for r in rows or []:
        try:
            p, s = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError):
            continue
        if s > 0:
            out.append((p, s))
    return out


class _Gate:
    name, url, per_connection = "gate", "wss://api.gateio.ws/ws/v4/", 100

    def subscribe(self, symbols):
        return [{"time": int(time.time()), "channel": "spot.order_book", "event": "subscribe",
                 "payload": [s, str(LEVELS), "100ms"]} for s in symbols]

    def ping(self):
        return {"time": int(time.time()), "channel": "spot.ping"}

    def parse(self, msg):
        if not isinstance(msg, dict) or msg.get("channel") != "spot.order_book" or msg.get("event") != "update":
            return None
        r = msg.get("result") or {}
        return r.get("s"), int(r.get("t") or 0), _levels(r.get("bids")), _levels(r.get("asks"))


class _Mexc:
    name, url, per_connection = "mexc", "wss://wbs-api.mexc.com/ws", 25

    def subscribe(self, symbols):
        return [{"method": "SUBSCRIPTION", "params": [f"spot@public.limit.depth.v3.api.pb@{s}@20" for s in symbols]}]

    def ping(self):
        return {"method": "PING"}

    def parse(self, msg):
        return None  # binary frames are parsed by parse_mexc


ADAPTERS = {"gate": _Gate, "mexc": _Mexc}


class VenueBooks:
    """One venue's books over as many connections as its per-connection cap needs."""

    def __init__(self, session: aiohttp.ClientSession, venue: str, symbols: list[str]) -> None:
        self.session, self.venue = session, venue
        self.symbols = sorted(set(symbols))
        self.latest: dict[str, tuple] = {}
        """symbol -> (venue ms, bids, asks, received)."""
        self._built: dict[str, tuple[float, OrderBook]] = {}
        self.errors = 0
        self.messages = 0

    async def run(self, stop: asyncio.Event) -> None:
        cls = ADAPTERS[self.venue]
        groups = [self.symbols[i:i + cls.per_connection] for i in range(0, len(self.symbols), cls.per_connection)]
        await asyncio.gather(*(self._connection(cls(), g, stop) for g in groups))

    async def _connection(self, adapter, symbols: list[str], stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                async with self.session.ws_connect(adapter.url, heartbeat=None, max_msg_size=0,
                                                   timeout=aiohttp.ClientWSTimeout(ws_close=10)) as ws:
                    for m in adapter.subscribe(symbols):
                        await ws.send_json(m)
                        await asyncio.sleep(0.05)
                    last_ping = last_frame = time.time()
                    backoff = 1.0
                    if self.venue == "gate":
                        asyncio.create_task(self._seed_gate(symbols, time.time()))
                    while not stop.is_set():
                        if time.time() - last_ping > 20.0:
                            await ws.send_json(adapter.ping())
                            last_ping = time.time()
                        try:
                            msg = await ws.receive(timeout=5)
                        except asyncio.TimeoutError:
                            if time.time() - last_frame > SILENT_AFTER_S:
                                raise RuntimeError(f"{self.venue} feed silent for 30 s")
                            continue
                        last_frame = time.time()
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            try:
                                parsed = parse_mexc(msg.data) if self.venue == "mexc" else None
                            except Exception:  # noqa: BLE001 - a frame we cannot read is skipped
                                parsed = None
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            data = msg.data
                            parsed = adapter.parse(json.loads(data)) if data[:1] in "{[" else None
                        else:
                            raise RuntimeError(f"{self.venue} ws {msg.type}")
                        if not parsed:
                            continue
                        sym, ts, bids, asks = parsed
                        if sym and bids and asks:
                            self.latest[sym] = (ts, bids[:LEVELS], asks[:LEVELS], time.time())
                            self.messages += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                logger.warning("%s books dropped: %r", self.venue, exc)
            for s in symbols:
                self.latest.pop(s, None)
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2)

    async def _seed_gate(self, symbols, since: float) -> None:
        """Gate pushes a book only on change: a quiet market is seeded once by
        REST (at most 2 a second), never over a push."""
        await asyncio.sleep(20.0)
        for s in symbols:
            cur = self.latest.get(s)
            if cur is not None and cur[3] >= since:
                continue
            try:
                async with self.session.get("https://api.gateio.ws/api/v4/spot/order_book",
                                            params={"currency_pair": s, "limit": LEVELS},
                                            timeout=aiohttp.ClientTimeout(total=10)) as r:
                    j = await r.json(content_type=None)
                cur = self.latest.get(s)
                if (cur is None or cur[3] < since) and isinstance(j, dict):
                    bids, asks = _levels(j.get("bids")), _levels(j.get("asks"))
                    if bids and asks:
                        self.latest[s] = (int(j.get("current") or 0), bids[:LEVELS], asks[:LEVELS], time.time())
            except Exception as exc:  # noqa: BLE001
                logger.debug("gate seed %s failed: %r", s, exc)
            await asyncio.sleep(0.5)

    def book(self, symbol: str) -> tuple[OrderBook, float, str] | None:
        """The market's latest book: built once per push, however often read."""
        got = self.latest.get(symbol)
        if got is None:
            return None
        ts, bids, asks, received = got
        cached = self._built.get(symbol)
        if cached is None or cached[0] != received:
            book = OrderBook.from_raw(symbol, [[p, s] for p, s in bids], [[p, s] for p, s in asks], int(ts or 0))
            cached = self._built[symbol] = (received, book)
        book = cached[1]
        return (book, time.time() - received, "push") if book.is_valid else None


class WatchBooks:
    """``book(venue, symbol)`` over the watched venues' websockets."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self.venues: dict[str, VenueBooks] = {}
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    async def start(self, symbols: dict[str, list[str]]) -> None:
        await self.stop()
        self._stop = asyncio.Event()
        self.venues = {v: VenueBooks(self.session, v, s) for v, s in symbols.items() if s and v in ADAPTERS}
        self._tasks = [asyncio.create_task(books.run(self._stop)) for books in self.venues.values()]

    async def stop(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutting down
                pass
        self._tasks = []

    def book(self, venue: str, symbol: str) -> tuple[OrderBook, float, str] | None:
        books = self.venues.get(venue)
        return books.book(symbol) if books is not None else None

    def stats(self) -> dict:
        return {v: {"books": len(b.latest), "markets": len(b.symbols), "drops": b.errors}
                for v, b in self.venues.items()}
