"""The state the scanner and the trader share: one SQLite file.

The scanner writes what it sees (the route universe, paper trades, the
seconds it watched each route, the list); the trader reads the list and
writes what it does with the money (allocations, transfers, cycles).  One
file, opened by both processes in WAL mode, so a reader never waits for the
writer and a crash leaves every committed row in place.

Rows that carry structure keep it as JSON beside the columns queries need:
the route's whole specification, a paper trade's priced legs, a list row.
A column is added only when something selects or sorts on it.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routes (
    route_id TEXT PRIMARY KEY,
    venue TEXT NOT NULL,
    symbol TEXT NOT NULL,
    chain TEXT NOT NULL,
    pool TEXT NOT NULL,
    tradable INTEGER NOT NULL,
    offlist TEXT NOT NULL,
    updated_at REAL NOT NULL,
    spec TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id TEXT NOT NULL,
    source TEXT NOT NULL,
    t REAL NOT NULL,
    direction TEXT NOT NULL,
    notional REAL NOT NULL,
    decided REAL NOT NULL,
    delivered REAL NOT NULL,
    robust REAL,
    reverted INTEGER NOT NULL,
    exposed INTEGER NOT NULL,
    residual_usd REAL NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS paper_trades_route_t ON paper_trades (route_id, t);
CREATE TABLE IF NOT EXISTS observations (
    route_id TEXT NOT NULL,
    source TEXT NOT NULL,
    start REAL NOT NULL,
    end REAL NOT NULL,
    seconds REAL NOT NULL,
    detail TEXT NOT NULL,
    PRIMARY KEY (route_id, source, start)
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    start REAL NOT NULL,
    end REAL NOT NULL,
    seconds REAL NOT NULL,
    max_edge_bps REAL NOT NULL,
    trades INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS episodes_route ON episodes (route_id, start);
CREATE TABLE IF NOT EXISTS scores (
    t REAL NOT NULL,
    route_id TEXT NOT NULL,
    rank INTEGER NOT NULL,
    score REAL,
    row TEXT NOT NULL,
    PRIMARY KEY (t, route_id)
);
CREATE TABLE IF NOT EXISTS transfers (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    row TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transfers_status ON transfers (status);
CREATE TABLE IF NOT EXISTS cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id TEXT NOT NULL,
    t REAL NOT NULL,
    direction TEXT NOT NULL,
    notional REAL NOT NULL,
    pnl_usd REAL,
    complete INTEGER NOT NULL,
    exposed INTEGER NOT NULL,
    row TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cycles_route_t ON cycles (route_id, t);
"""


def _dumps(value: object) -> str:
    return json.dumps(value, default=str, sort_keys=True)


class Store:
    """``Store(path)``: the shared state, opened in WAL mode.

    Every write commits at once.  The scanner writes a few rows a minute and
    the trader reads them; neither holds a transaction open across an await.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.executescript(SCHEMA)
        if self.meta("schema_version") is None:
            self.set_meta("schema_version", SCHEMA_VERSION)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Several writes that stand or fall together."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # -- meta ----------------------------------------------------------------

    def meta(self, key: str, default: object = None) -> object:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row is not None else default

    def set_meta(self, key: str, value: object) -> None:
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, _dumps(value)),
        )

    # -- routes --------------------------------------------------------------

    def upsert_routes(self, specs: Iterable[dict]) -> int:
        """Write each route's whole specification, keyed by ``route_id``."""
        rows = [
            (
                spec["route_id"], spec["venue"], spec["symbol"], spec["chain"], spec["pool"],
                1 if spec.get("tradable") else 0, _dumps(spec.get("offlist") or []),
                float(spec.get("updated_at") or time.time()), _dumps(spec),
            )
            for spec in specs
        ]
        with self.transaction() as db:
            db.executemany(
                "INSERT INTO routes (route_id, venue, symbol, chain, pool, tradable, offlist, updated_at, spec) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(route_id) DO UPDATE SET "
                "venue = excluded.venue, symbol = excluded.symbol, chain = excluded.chain, "
                "pool = excluded.pool, tradable = excluded.tradable, offlist = excluded.offlist, "
                "updated_at = excluded.updated_at, spec = excluded.spec",
                rows,
            )
        return len(rows)

    def routes(self) -> dict[str, dict]:
        """Every route ever written, by id, as its specification."""
        return {
            row["route_id"]: json.loads(row["spec"])
            for row in self.db.execute("SELECT route_id, spec FROM routes")
        }

    # -- paper trades ----------------------------------------------------------

    def add_paper_trade(self, trade: dict) -> int:
        """One paper trade, priced at our latency; returns its id."""
        cursor = self.db.execute(
            "INSERT INTO paper_trades (route_id, source, t, direction, notional, decided, delivered, robust, "
            "reverted, exposed, residual_usd, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                trade["route_id"], trade["source"], float(trade["t"]), trade["direction"],
                float(trade["notional"]), float(trade["decided"]), float(trade["delivered"]),
                None if trade.get("robust") is None else float(trade["robust"]),
                1 if trade.get("reverted") else 0, 1 if trade.get("exposed") else 0,
                float(trade.get("residual_usd") or 0.0), _dumps(trade.get("detail") or {}),
            ),
        )
        return int(cursor.lastrowid)

    def add_paper_trades(self, trades: Iterable[dict]) -> int:
        count = 0
        with self.transaction():
            for trade in trades:
                self.add_paper_trade(trade)
                count += 1
        return count

    def paper_trades(self, route_id: str | None = None, since: float = 0.0,
                     source_prefix: str = "") -> list[dict]:
        query = "SELECT * FROM paper_trades WHERE t >= ?"
        args: list = [since]
        if route_id is not None:
            query += " AND route_id = ?"
            args.append(route_id)
        if source_prefix:
            query += " AND source LIKE ?"
            args.append(source_prefix + "%")
        query += " ORDER BY t"
        out = []
        for row in self.db.execute(query, args):
            item = dict(row)
            item["detail"] = json.loads(item["detail"])
            item["reverted"] = bool(item["reverted"])
            item["exposed"] = bool(item["exposed"])
            out.append(item)
        return out

    def delete_source(self, source_prefix: str) -> None:
        """Remove every row a source wrote, so a seed can be imported again."""
        with self.transaction() as db:
            db.execute("DELETE FROM paper_trades WHERE source LIKE ?", (source_prefix + "%",))
            db.execute("DELETE FROM observations WHERE source LIKE ?", (source_prefix + "%",))

    # -- observation time ------------------------------------------------------

    def add_observation(self, route_id: str, source: str, start: float, end: float, seconds: float,
                        detail: dict | None = None) -> None:
        """Seconds a route was watched in ``[start, end)``: the denominator of
        every per-day figure.  One row per route, source and window."""
        self.db.execute(
            "INSERT INTO observations (route_id, source, start, end, seconds, detail) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(route_id, source, start) DO UPDATE SET end = excluded.end, "
            "seconds = excluded.seconds, detail = excluded.detail",
            (route_id, source, float(start), float(end), float(seconds), _dumps(detail or {})),
        )

    def add_observations(self, rows: Iterable[tuple]) -> None:
        with self.transaction():
            for row in rows:
                self.add_observation(*row)

    def observations(self, route_id: str | None = None, since: float = 0.0) -> list[dict]:
        query = "SELECT * FROM observations WHERE end >= ?"
        args: list = [since]
        if route_id is not None:
            query += " AND route_id = ?"
            args.append(route_id)
        out = []
        for row in self.db.execute(query + " ORDER BY start", args):
            item = dict(row)
            item["detail"] = json.loads(item["detail"])
            out.append(item)
        return out

    # -- episodes --------------------------------------------------------------

    def add_episode(self, route_id: str, direction: str, start: float, end: float, seconds: float,
                    max_edge_bps: float, trades: int) -> None:
        """A run of consecutive seconds in which the decision said trade."""
        self.db.execute(
            "INSERT INTO episodes (route_id, direction, start, end, seconds, max_edge_bps, trades) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (route_id, direction, float(start), float(end), float(seconds), float(max_edge_bps), int(trades)),
        )

    def episodes(self, route_id: str | None = None, since: float = 0.0) -> list[dict]:
        query = "SELECT * FROM episodes WHERE end >= ?"
        args: list = [since]
        if route_id is not None:
            query += " AND route_id = ?"
            args.append(route_id)
        return [dict(row) for row in self.db.execute(query + " ORDER BY start", args)]

    # -- the list ----------------------------------------------------------------

    def write_scores(self, t: float, rows: list[dict]) -> None:
        """One snapshot of the list; the latest is what the allocator reads."""
        with self.transaction() as db:
            db.executemany(
                "INSERT OR REPLACE INTO scores (t, route_id, rank, score, row) VALUES (?, ?, ?, ?, ?)",
                [(float(t), row["route_id"], int(row["rank"]), row.get("score"), _dumps(row)) for row in rows],
            )
        self.set_meta("scores_t", float(t))

    # -- transfers (the trader's) ---------------------------------------------------

    def save_transfer(self, transfer: dict) -> None:
        """Write a transfer's whole state; called at every change, before the
        step that follows it, so a crash leaves the last thing known."""
        self.db.execute(
            "INSERT INTO transfers (id, kind, currency, status, created_at, updated_at, row) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET status = excluded.status, "
            "updated_at = excluded.updated_at, row = excluded.row",
            (transfer["id"], transfer["kind"], transfer["currency"], transfer["status"],
             float(transfer["created_at"]), float(transfer["updated_at"]), _dumps(transfer)),
        )

    def transfers(self, statuses: Iterable[str] | None = None, since: float = 0.0) -> list[dict]:
        query = "SELECT row FROM transfers WHERE created_at >= ?"
        args: list = [since]
        statuses = list(statuses or [])
        if statuses:
            query += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        return [json.loads(row["row"]) for row in self.db.execute(query + " ORDER BY created_at", args)]

    # -- live cycles (the trader's) -------------------------------------------------------

    def add_cycle(self, route_id: str, t: float, direction: str, notional: float, pnl_usd: float | None,
                  complete: bool, exposed: bool, row: dict) -> None:
        self.db.execute(
            "INSERT INTO cycles (route_id, t, direction, notional, pnl_usd, complete, exposed, row) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (route_id, float(t), direction, float(notional), pnl_usd, 1 if complete else 0, 1 if exposed else 0,
             _dumps(row)),
        )

    def cycles(self, route_id: str | None = None, since: float = 0.0) -> list[dict]:
        query = "SELECT * FROM cycles WHERE t >= ?"
        args: list = [since]
        if route_id is not None:
            query += " AND route_id = ?"
            args.append(route_id)
        out = []
        for row in self.db.execute(query + " ORDER BY t", args):
            item = dict(row)
            item["row"] = json.loads(item["row"])
            out.append(item)
        return out

    def latest_scores(self) -> tuple[float, list[dict]]:
        t = self.meta("scores_t")
        if t is None:
            return 0.0, []
        rows = [
            json.loads(row["row"])
            for row in self.db.execute("SELECT row FROM scores WHERE t = ? ORDER BY rank", (float(t),))
        ]
        return float(t), rows
