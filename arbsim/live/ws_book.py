"""KuCoin's order book as its public websocket pushes it, for the live path.

The decision used to price the hedge on a REST snapshot read before a person
confirmed the cycle, so by the time anything was sent the book was up to 30 s
old.  This keeps the market's current book in memory from KuCoin's public
``/spotMarket/level2Depth50`` channel -- pushed on every change, no key, nothing
sent but the subscription and pings -- so the cycle can be priced again, on the
book as it stands, in the second before it is sent.

Rules the state keeps, each one a failure seen elsewhere in this project:

* a book is served only while its connection is known to be alive: no frame,
  not even a pong, for ``SILENT_AFTER_S`` means the feed is dead, and a dead
  feed's last book is not the market;
* on a drop every book of that connection is forgotten; a book arrives again
  only from the venue (a push, or the REST seed after resubscribing);
* the REST seed exists because this channel sends nothing for a market until
  it changes; a seed never overwrites a push received after it was requested.

Nothing here can place an order.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field

import aiohttp

from arbsim.core.orderbook import OrderBook

logger = logging.getLogger(__name__)

BULLET_URL = "https://api.kucoin.com/api/v1/bullet-public"
REST_BOOK_URL = "https://api.kucoin.com/api/v1/market/orderbook/level2_100"
TOPIC = "/spotMarket/level2Depth50"
SILENT_AFTER_S = 30.0
"""A connection that has delivered no frame for this long is treated as dead."""
SEED_AFTER_S = 3.0
"""A market with no push this long after subscribing is read once by REST."""


@dataclass
class _Entry:
    book: OrderBook
    received_at: float
    source: str          # "push" or "seed"
    epoch: int           # the connection it arrived on


@dataclass
class BookState:
    """What the stream knows, separate from the network so it can be tested."""

    books: dict[str, _Entry] = field(default_factory=dict)
    epoch: int = 0
    connected: bool = False
    last_frame_at: float = 0.0
    subscribed_at: float = 0.0
    acked: bool = False
    """The venue confirmed our subscription on this connection.  Until it has,
    nothing is served: a subscription refused in silence left a REST seed
    served for as long as pongs arrived, an hour in the review's test
    (2026-09-29)."""

    def connect(self, now: float) -> int:
        self.epoch += 1
        self.connected = True
        self.acked = False
        self.last_frame_at = now
        self.subscribed_at = now
        return self.epoch

    def ack(self) -> None:
        self.acked = True

    def frame(self, now: float) -> None:
        self.last_frame_at = now

    def drop(self) -> None:
        """The connection is gone: nothing it delivered is current any more."""
        self.connected = False
        self.acked = False
        self.books.clear()

    def alive(self, now: float) -> bool:
        return self.connected and now - self.last_frame_at <= SILENT_AFTER_S

    def push(self, symbol: str, bids: list, asks: list, timestamp_ms: int, now: float) -> bool:
        book = OrderBook.from_raw(symbol=symbol, bids=bids, asks=asks, timestamp_ms=int(timestamp_ms or 0))
        if not book.is_valid:
            return False
        self.books[symbol] = _Entry(book, now, "push", self.epoch)
        return True

    def seed(self, symbol: str, bids: list, asks: list, timestamp_ms: int, sequence: int,
             requested_at: float, now: float) -> bool:
        """A REST snapshot, kept only if no push arrived since it was asked for
        and the connection it was asked on is still the current one."""
        current = self.books.get(symbol)
        if current is not None and current.received_at >= requested_at:
            return False
        if not self.connected:
            return False
        book = OrderBook.from_raw(symbol=symbol, bids=bids, asks=asks,
                                  timestamp_ms=int(timestamp_ms or 0), sequence=int(sequence or 0))
        if not book.is_valid:
            return False
        self.books[symbol] = _Entry(book, now, "seed", self.epoch)
        return True

    def book(self, symbol: str, now: float) -> tuple[OrderBook, float, str] | None:
        """(book, seconds since it was received, source), or None when the
        feed cannot vouch for it."""
        if not self.alive(now) or not self.acked:
            return None
        entry = self.books.get(symbol)
        if entry is None or entry.epoch != self.epoch:
            return None
        return entry.book, now - entry.received_at, entry.source


class KuCoinBookStream:
    """``async with KuCoinBookStream(session, ["POP-USDT"]) as stream: stream.book("POP-USDT")``"""

    def __init__(self, session: aiohttp.ClientSession, symbols: list[str]) -> None:
        self.session = session
        self.symbols = sorted(set(symbols))
        self.state = BookState()
        self.reconnects = 0
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def __aenter__(self) -> "KuCoinBookStream":
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutting down
                pass

    def book(self, symbol: str) -> tuple[OrderBook, float, str] | None:
        return self.state.book(symbol, time.time())

    async def wait_for(self, symbol: str, timeout: float) -> tuple[OrderBook, float, str] | None:
        end = time.time() + timeout
        while time.time() < end:
            got = self.book(symbol)
            if got is not None:
                return got
            await asyncio.sleep(0.1)
        return self.book(symbol)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self._session_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                logger.warning("kucoin book stream dropped: %r", exc)
            self.state.drop()
            self.reconnects += 1
            await asyncio.sleep(min(10.0, 1.0 * self.reconnects))

    async def _seed(self, requested_at: float) -> None:
        await asyncio.sleep(SEED_AFTER_S)
        for symbol in self.symbols:
            if self.book(symbol) is not None:
                continue
            asked = time.time()
            try:
                async with self.session.get(REST_BOOK_URL, params={"symbol": symbol},
                                            timeout=aiohttp.ClientTimeout(total=10)) as response:
                    payload = await response.json(content_type=None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("seeding %s failed: %r", symbol, exc)
                continue
            data = (payload or {}).get("data") or {}
            if (payload or {}).get("code") == "200000":
                self.state.seed(symbol, data.get("bids") or [], data.get("asks") or [],
                                int(data.get("time") or 0), int(data.get("sequence") or 0),
                                max(asked, requested_at), time.time())

    async def _session_once(self) -> None:
        async with self.session.post(BULLET_URL, timeout=aiohttp.ClientTimeout(total=10)) as response:
            bullet = await response.json(content_type=None)
        token = bullet["data"]["token"]
        server = bullet["data"]["instanceServers"][0]
        ping_s = float(server.get("pingInterval", 18000)) / 1000.0
        url = f"{server['endpoint']}?token={token}&connectId={uuid.uuid4().hex}"
        async with self.session.ws_connect(url, heartbeat=None, max_msg_size=0) as ws:
            await ws.receive_json(timeout=10)  # welcome
            now = time.time()
            self.state.connect(now)
            subscribe_id = uuid.uuid4().hex
            await ws.send_json({"id": subscribe_id, "type": "subscribe",
                                "topic": f"{TOPIC}:{','.join(self.symbols)}",
                                "privateChannel": False, "response": True})
            seeding = asyncio.create_task(self._seed(now))
            last_ping = time.time()
            try:
                while not self._stop.is_set():
                    if time.time() - last_ping > ping_s * 0.8:
                        await ws.send_json({"id": uuid.uuid4().hex, "type": "ping"})
                        last_ping = time.time()
                    try:
                        msg = await ws.receive(timeout=5)
                    except asyncio.TimeoutError:
                        if not self.state.alive(time.time()):
                            raise RuntimeError(f"no frame for {SILENT_AFTER_S:.0f} s")
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        raise RuntimeError(f"websocket {msg.type}")
                    self.state.frame(time.time())
                    frame = json.loads(msg.data)
                    kind = frame.get("type")
                    if kind == "error":
                        # a refused subscription or a broken session: nothing
                        # this connection delivers can be vouched for
                        raise RuntimeError(f"the venue sent an error frame: {str(frame)[:200]}")
                    if kind == "ack" and frame.get("id") == subscribe_id:
                        self.state.ack()
                        continue
                    if kind != "message" or not str(frame.get("topic", "")).startswith(TOPIC):
                        continue
                    symbol = frame["topic"].split(":", 1)[1]
                    data = frame.get("data") or {}
                    self.state.push(symbol, data.get("bids") or [], data.get("asks") or [],
                                    int(data.get("timestamp") or 0), time.time())
            finally:
                seeding.cancel()
