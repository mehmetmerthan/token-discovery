"""The live path's journal: every step and every figure of a cycle, as it happens.

A loss has to be explained afterwards from what was written down at the time:
the book and the pool the decision saw, the prices when it was sent, the
transactions as built and as mined, the exchange's own answers, the delivery, the
fill, and what the market did in the seconds around them.  The audit log
(``SafetyRails.record``) keeps what safety needs -- intents, outcomes, exposures;
this keeps what analysis needs, in one JSON line per event:

    {"t": 1790670602.1234, "mono": 12.3456, "level": "INFO", "logger": "...",
     "event": "swap_sent", ...fields}

``t`` is the wall clock (UTC seconds), ``mono`` seconds since the journal opened
on a monotonic clock, so step-to-step latencies are exact even if the wall clock
steps.  The modules' ordinary log messages (warnings, retries) land in the same
file as ``{"msg": ...}`` lines, in order with the events.

Modules call ``event(name, **fields)``; nothing is written unless a journal was
opened (``open_journal``), and a failure to write never reaches the caller: the
journal must not be able to stop a hedge.

**Nothing secret is ever written.**  Fields named like a key, a secret, a
passphrase, a signature, a private key or an authorisation header are replaced by
``"[redacted]"`` at any depth, and signed request headers are never passed in.
``tests/test_live_journal.py`` checks both.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import re
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from decimal import Decimal
from pathlib import Path

JOURNAL_LOGGER = "arbsim.live.journal"
_log = logging.getLogger(JOURNAL_LOGGER)
_T0 = time.perf_counter()

SECRET_KEYS = re.compile(
    r"(secret|passphrase|signature|sign\b|private|api[-_]?key|kc-api|authori[sz]ation|mnemonic|raw_signed|"
    r"_private_key|password)",
    re.IGNORECASE,
)
REDACTED = "[redacted]"
MAX_TEXT = 4000
MAX_ITEMS = 200


def scrub(value: object, depth: int = 0) -> object:
    """A JSON-safe copy of ``value`` with anything secret-looking removed."""
    if depth > 8:
        return "[too deep]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + "...[cut]"
    if isinstance(value, bytes):
        return f"[{len(value)} bytes]"
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:MAX_ITEMS]:
            key = str(k)
            out[key] = REDACTED if SECRET_KEYS.search(key) else scrub(v, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [scrub(v, depth + 1) for v in list(value)[:MAX_ITEMS]]
    if is_dataclass(value) and not isinstance(value, type):
        try:
            return scrub(asdict(value), depth + 1)
        except Exception:  # noqa: BLE001 - a dataclass holding something odd
            return str(value)[:MAX_TEXT]
    if hasattr(value, "as_dict"):
        try:
            return scrub(value.as_dict(), depth + 1)
        except Exception:  # noqa: BLE001
            pass
    return str(value)[:MAX_TEXT]


def code_version() -> str:
    """The commit the running code came from ("+dirty" when tracked files differ), or ""."""
    import subprocess

    root = Path(__file__).resolve().parents[2]
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              timeout=5, cwd=root).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], capture_output=True,
                               text=True, timeout=5, cwd=root).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""
    return head + ("+dirty" if dirty else "")


def enabled() -> bool:
    return _log.isEnabledFor(logging.INFO) and bool(_handlers)


_CONTEXT: contextvars.ContextVar[dict] = contextvars.ContextVar("journal_context", default={})
"""Fields every event written inside ``context(...)`` carries: the multi-route
trader names the route, so each cycle's events say which route they belong to
without every module having to be told."""

_RECENT: deque = deque(maxlen=500)
"""The latest events' names, times and labels, kept in memory for the process
that wrote them: the trader measures each cycle's latency from them."""


@contextmanager
def context(**fields):
    token = _CONTEXT.set({**_CONTEXT.get(), **fields})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def recent(since: float = 0.0) -> list[dict]:
    """The events written since ``since`` (wall clock), oldest first."""
    return [entry for entry in list(_RECENT) if entry["t"] >= since]


def event(name: str, **fields) -> None:
    """Write one event; a no-op when no journal is open; never raises."""
    if not _handlers:
        return
    try:
        merged = {**_CONTEXT.get(), **fields}
        _RECENT.append({"event": name, "t": time.time(),
                        **{k: merged[k] for k in ("label", "route", "direction") if k in merged}})
        _log.info(name, extra={"journal_event": name, "journal_fields": scrub(merged)})
    except Exception:  # noqa: BLE001 - the journal never stops a trade
        pass


def levels(side, n: int = 20) -> list:
    """Top ``n`` levels of a book side as [[price, size], ...] (prices and sizes as numbers)."""
    out = []
    for level in list(side or ())[:n]:
        price = getattr(level, "price", None)
        size = getattr(level, "size", None)
        if price is None and isinstance(level, (list, tuple)) and len(level) >= 2:
            price, size = level[0], level[1]
        try:
            out.append([float(price), float(size)])
        except (TypeError, ValueError):
            continue
    return out


def book_fields(book, n: int = 20) -> dict:
    """A book as the journal keeps it: top ``n`` levels a side and its stamps."""
    if book is None:
        return {"book": None}
    return {
        "bids": levels(getattr(book, "bids", None), n),
        "asks": levels(getattr(book, "asks", None), n),
        "book_ts_ms": getattr(book, "timestamp_ms", None),
        "sequence": getattr(book, "sequence", None),
    }


class JsonLinesHandler(logging.Handler):
    """Writes each record as one JSON line, flushed at once."""

    def __init__(self, path: Path) -> None:
        super().__init__(level=logging.DEBUG)
        self.path = path
        self._fh = open(path, "a", encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = {
                "t": round(record.created, 4),
                "mono": round(time.perf_counter() - _T0, 4),
                "level": record.levelname,
                "logger": record.name,
            }
            name = getattr(record, "journal_event", None)
            if name:
                line["event"] = name
                fields = getattr(record, "journal_fields", {}) or {}
                for key, value in fields.items():
                    if key not in line:
                        line[key] = value
            else:
                line["msg"] = scrub(record.getMessage())
                if record.exc_info:
                    line["exc"] = scrub(self.formatException(record.exc_info))
            self._fh.write(json.dumps(line, default=str) + "\n")
            self._fh.flush()
        except Exception:  # noqa: BLE001
            self.handleError(record)

    def close(self) -> None:
        try:
            self._fh.close()
        finally:
            super().close()


_handlers: list[JsonLinesHandler] = []


def open_journal(directory: Path, label: str, loggers: tuple[str, ...] = ("arbsim", "live_once")) -> Path:
    """Start a journal file ``<directory>/<UTC stamp>_<label>.jsonl`` and send
    every event, and every log message of ``loggers`` down to DEBUG, into it."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)[:40] or "run"
    path = directory / f"{stamp}_{safe}.jsonl"
    handler = JsonLinesHandler(path)
    for name in loggers:
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
    _handlers.append(handler)
    return path


def close_journal() -> None:
    for handler in list(_handlers):
        for name in ("arbsim", "live_once"):
            logging.getLogger(name).removeHandler(handler)
        handler.close()
        _handlers.remove(handler)


async def record_neighbours(rpc, chain: str, pool: str, block: int, our_tx: str, *, around: int = 2,
                            max_senders: int = 25) -> int:
    """Journal every event ``pool`` emitted from ``around`` blocks before the
    swap's block to ``around`` after, each with its transaction's position and
    sender: who else traded the pool next to us, and in what order.  Runs after
    the cycle; returns the number of events written into ``pool_logs``, and
    never raises."""
    try:
        head = await rpc.block_number(chain)
        found = await rpc.logs(chain, pool, block - around, min(block + around, head))
    except Exception as exc:  # noqa: BLE001 - the analysis is not worth an error
        event("pool_logs_error", block=block, error=f"{type(exc).__name__}: {exc}")
        return 0

    def number(value) -> int | None:
        try:
            return int(str(value), 16)
        except (TypeError, ValueError):
            return None

    senders: dict[str, dict] = {}
    for tx_hash in dict.fromkeys(str(entry.get("transactionHash")) for entry in found):
        if len(senders) >= max_senders:
            break
        try:
            tx = await rpc.transaction(chain, tx_hash) or {}
        except Exception:  # noqa: BLE001
            tx = {}
        senders[tx_hash] = {"from": tx.get("from"), "to": tx.get("to"), "gas_price": number(tx.get("gasPrice")),
                            "priority_fee": number(tx.get("maxPriorityFeePerGas"))}
    ours = (our_tx or "").lower()
    rows = []
    for entry in found:
        tx_hash = str(entry.get("transactionHash"))
        topics = entry.get("topics") or []
        rows.append({"block": number(entry.get("blockNumber")), "tx_index": number(entry.get("transactionIndex")),
                     "log_index": number(entry.get("logIndex")), "tx": tx_hash, "ours": tx_hash.lower() == ours,
                     "topic0": topics[0] if topics else None, "topics": topics[1:], "data": entry.get("data"),
                     **senders.get(tx_hash, {})})
    event("pool_logs", chain=chain, pool=pool, block=block, around=around, our_tx=our_tx, logs=rows)
    return len(rows)


class Tape:
    """Records the exchange book (on every change) and the pool (every
    ``pool_every`` s) while a cycle runs and for a while after it, so the
    journal shows what the market did around each step."""

    def __init__(self, stream, symbol: str, rpc, chain: str, pool: str, base: str, quote: str,
                 *, book_every: float = 0.1, pool_every: float = 0.5, depth: int = 10) -> None:
        self.stream, self.symbol, self.rpc = stream, symbol, rpc
        self.chain, self.pool, self.base, self.quote = chain, pool, base, quote
        self.book_every, self.pool_every, self.depth = book_every, pool_every, depth
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.books = 0
        self.pools = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except Exception:  # noqa: BLE001
                self._task.cancel()

    async def _run(self) -> None:
        last_book = None
        next_pool = 0.0
        while not self._stop.is_set():
            now = time.time()
            try:
                got = self.stream.book(self.symbol) if self.stream is not None else None
                if got is not None:
                    book, age, source = got
                    top = (levels(book.bids, self.depth), levels(book.asks, self.depth))
                    if top != last_book:
                        last_book = top
                        self.books += 1
                        event("tape_book", bids=top[0], asks=top[1], age_s=round(age, 3), source=source)
                if self.rpc is not None and now >= next_pool:
                    next_pool = now + self.pool_every
                    reading = await self.rpc.read_price(self.chain, self.pool, self.base, self.quote)
                    if reading is not None:
                        self.pools += 1
                        event("tape_pool", price_native=getattr(reading, "price_native", None),
                              reserve_base=getattr(reading, "reserve_base", None),
                              reserve_quote=getattr(reading, "reserve_quote", None),
                              block=getattr(reading, "block", None))
            except Exception as exc:  # noqa: BLE001 - the tape never stops a trade
                event("tape_error", error=f"{type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.book_every)
            except asyncio.TimeoutError:
                pass
