"""KuCoin's books for every market in the universe, from its public websocket.

``arbsim.live.ws_book.KuCoinBookStream`` keeps one route's book; the scanner
needs a hundred and more.  KuCoin documents the limits this works inside
(``docs/research/kucoin-api-2026.md``, section 6): "A topic supports up to
100 symbols", at most 400 topics per connection, 100 messages a client may
send per 10 s.  So the markets are split into connections of at most
``SYMBOLS_PER_CONNECTION``, each subscribing in topics of at most 100 symbols.

Each connection keeps its own ``BookState`` -- the live stream's rules, not a
copy of them: a book is served only while its connection is known alive and
every one of its subscriptions acknowledged; a dropped connection forgets
its books; a quiet market (no push until it changes) is seeded once by REST,
never over a push.  Seeds share one rate limit across connections, inside
KuCoin's public budget (2,000 weight per 30 s).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

import aiohttp

from ..core.orderbook import OrderBook
from ..exchanges.http import RateLimiter
from ..live.ws_book import BULLET_URL, REST_BOOK_URL, SEED_AFTER_S, TOPIC, BookState

logger = logging.getLogger(__name__)

SYMBOLS_PER_TOPIC = 100
SYMBOLS_PER_CONNECTION = 300
SEED_RATE_PER_S = 4.0


class _Connection:
    """One websocket connection and the markets it carries."""

    def __init__(self, session: aiohttp.ClientSession, symbols: list[str], seeds: RateLimiter) -> None:
        self.session = session
        self.symbols = sorted(set(symbols))
        self.seeds = seeds
        self.state = BookState()
        self.reconnects = 0
        self.messages = 0
        self.seeded = 0

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self._session_once(stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                logger.warning("kucoin books (%d markets) dropped: %r", len(self.symbols), exc)
            self.state.drop()
            if stop.is_set():
                return
            self.reconnects += 1
            await asyncio.sleep(min(10.0, 1.0 * self.reconnects))

    async def _seed(self, requested_at: float) -> None:
        await asyncio.sleep(SEED_AFTER_S)
        for symbol in self.symbols:
            if self.state.book(symbol, time.time()) is not None:
                continue
            await self.seeds.acquire()
            asked = time.time()
            try:
                async with self.session.get(REST_BOOK_URL, params={"symbol": symbol},
                                            timeout=aiohttp.ClientTimeout(total=10)) as response:
                    payload = await response.json(content_type=None)
            except Exception as exc:  # noqa: BLE001
                logger.debug("seeding %s failed: %r", symbol, exc)
                continue
            data = (payload or {}).get("data") or {}
            if (payload or {}).get("code") == "200000" and self.state.seed(
                    symbol, data.get("bids") or [], data.get("asks") or [], int(data.get("time") or 0),
                    int(data.get("sequence") or 0), max(asked, requested_at), time.time()):
                self.seeded += 1

    async def _session_once(self, stop: asyncio.Event) -> None:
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
            pending: set[str] = set()
            for start in range(0, len(self.symbols), SYMBOLS_PER_TOPIC):
                chunk = self.symbols[start:start + SYMBOLS_PER_TOPIC]
                subscribe_id = uuid.uuid4().hex
                pending.add(subscribe_id)
                await ws.send_json({"id": subscribe_id, "type": "subscribe", "topic": f"{TOPIC}:{','.join(chunk)}",
                                    "privateChannel": False, "response": True})
                await asyncio.sleep(0.2)  # far inside 100 messages per 10 s
            seeding = asyncio.create_task(self._seed(now))
            last_ping = time.time()
            try:
                while not stop.is_set():
                    if time.time() - last_ping > ping_s * 0.8:
                        await ws.send_json({"id": uuid.uuid4().hex, "type": "ping"})
                        last_ping = time.time()
                    try:
                        msg = await ws.receive(timeout=5)
                    except asyncio.TimeoutError:
                        if not self.state.alive(time.time()):
                            raise RuntimeError("no frame for 30 s")
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        raise RuntimeError(f"websocket {msg.type}")
                    self.state.frame(time.time())
                    frame = json.loads(msg.data)
                    kind = frame.get("type")
                    if kind == "error":
                        raise RuntimeError(f"the venue sent an error frame: {str(frame)[:200]}")
                    if kind == "ack" and frame.get("id") in pending:
                        pending.discard(frame.get("id"))
                        if not pending:
                            # every topic of this connection is acknowledged
                            self.state.ack()
                        continue
                    if kind != "message" or not str(frame.get("topic", "")).startswith(TOPIC):
                        continue
                    symbol = frame["topic"].split(":", 1)[1]
                    data = frame.get("data") or {}
                    if self.state.push(symbol, data.get("bids") or [], data.get("asks") or [],
                                       int(data.get("timestamp") or 0), time.time()):
                        self.messages += 1
            finally:
                seeding.cancel()


class KuCoinBooks:
    """``async with KuCoinBooks(session, symbols) as books: books.book("WOD-USDT")``

    ``book(symbol)`` is ``(book, seconds since received, "push" | "seed")`` or
    ``None`` when no live connection can vouch for one.  ``set_symbols``
    re-plans the connections when the universe changes.
    """

    def __init__(self, session: aiohttp.ClientSession, symbols: list[str],
                 seed_rate_per_s: float = SEED_RATE_PER_S) -> None:
        self.session = session
        self.seeds = RateLimiter(seed_rate_per_s)
        self.symbols: list[str] = []
        self.connections: list[_Connection] = []
        self._where: dict[str, _Connection] = {}
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()
        self._pending_symbols = sorted(set(symbols))

    async def __aenter__(self) -> "KuCoinBooks":
        self._start(self._pending_symbols)
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stop_all()

    def _start(self, symbols: list[str]) -> None:
        self._stop = asyncio.Event()
        self.symbols = sorted(set(symbols))
        self.connections = [
            _Connection(self.session, self.symbols[i:i + SYMBOLS_PER_CONNECTION], self.seeds)
            for i in range(0, len(self.symbols), SYMBOLS_PER_CONNECTION)
        ]
        self._where = {symbol: conn for conn in self.connections for symbol in conn.symbols}
        self._tasks = [asyncio.create_task(conn.run(self._stop)) for conn in self.connections]

    async def _stop_all(self) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutting down
                pass
        self._tasks = []

    async def set_symbols(self, symbols: list[str]) -> bool:
        """Subscribe to exactly ``symbols``; True when the connections changed."""
        wanted = sorted(set(symbols))
        if wanted == self.symbols:
            return False
        await self._stop_all()
        self._start(wanted)
        return True

    def book(self, symbol: str) -> tuple[OrderBook, float, str] | None:
        conn = self._where.get(symbol)
        return conn.state.book(symbol, time.time()) if conn is not None else None

    def stats(self) -> dict:
        now = time.time()
        return {
            "connections": len(self.connections),
            "alive": sum(1 for c in self.connections if c.state.alive(now) and c.state.acked),
            "reconnects": sum(c.reconnects for c in self.connections),
            "messages": sum(c.messages for c in self.connections),
            "seeded": sum(c.seeded for c in self.connections),
            "books": sum(1 for s in self.symbols if self.book(s) is not None),
            "markets": len(self.symbols),
        }
