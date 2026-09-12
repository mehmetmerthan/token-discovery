"""Incremental persistence for runs measured in days rather than minutes.

A twenty-minute run can afford to hold everything in memory and write one
report at the end.  A multi-day run cannot: the first unhandled exception,
dropped connection or closed laptop lid destroys the entire observation.
Four sequential twenty-minute runs already showed the same token's edge
moving from -6.7 to +39.1 bps of headroom, so the long run is the only way
to separate strategy from market weather -- and losing it at hour 23 would
mean starting that separation over.

Two things are written as the run proceeds:

``trades.jsonl``
    every settled cycle, appended the moment it books.  This is the record
    that matters, and it is never held only in memory.

``ticks.jsonl``
    one line per monitoring cycle, giving a timeline of coverage, latency
    and confirmation health that makes a partial run interpretable.

Both are append-only and flushed per write.  Reading a half-finished run is
therefore a normal operation rather than a recovery procedure.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class Checkpointer:
    """Appends run artefacts to disk as they are produced."""

    def __init__(self, directory: str | Path, snapshot_interval_seconds: float = 300.0):
        self.directory = Path(directory)
        self.snapshot_interval = snapshot_interval_seconds
        self.trades_path = self.directory / "trades.jsonl"
        self.ticks_path = self.directory / "ticks.jsonl"
        self._trades = None
        self._ticks = None
        self._last_snapshot = time.time()
        self.trades_written = 0
        self.ticks_written = 0
        self.snapshots_written = 0

    def open(self) -> None:
        """Create the directory and open the append streams."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self._trades = self.trades_path.open("a", encoding="utf-8")
        self._ticks = self.ticks_path.open("a", encoding="utf-8")

    def close(self) -> None:
        for handle in (self._trades, self._ticks):
            if handle is not None:
                handle.close()
        self._trades = None
        self._ticks = None

    def __enter__(self) -> Checkpointer:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def record_trades(self, records) -> None:
        """Append settled cycles. Failures here must never stop a run."""
        if self._trades is None:
            return
        for record in records:
            try:
                self._trades.write(json.dumps(record.as_dict(), default=str) + "\n")
                self.trades_written += 1
            except (OSError, TypeError, ValueError) as exc:
                logger.warning("could not checkpoint trade: %s", exc)
        try:
            self._trades.flush()
        except OSError as exc:
            logger.warning("could not flush trades: %s", exc)

    def record_tick(self, report, extra: dict | None = None) -> None:
        """Append one cycle's metrics, giving a partial run a timeline."""
        if self._ticks is None:
            return
        payload = {
            "index": report.index,
            "timestamp": round(report.timestamp, 3),
            "duration_seconds": round(report.duration_seconds, 3),
            "routes_screened": report.routes_screened,
            "routes_evaluated": report.routes_evaluated,
            "chain_confirmed": report.chain_confirmed,
            "trades": report.trades,
            "profit_usd": round(report.profit_usd, 6),
        }
        if extra:
            payload.update(extra)
        try:
            self._ticks.write(json.dumps(payload, default=str) + "\n")
            self._ticks.flush()
            self.ticks_written += 1
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("could not checkpoint tick: %s", exc)

    def due_for_snapshot(self, now: float | None = None) -> bool:
        """Whether enough time has passed to rewrite the full report."""
        if self.snapshot_interval <= 0:
            return False
        return (now or time.time()) - self._last_snapshot >= self.snapshot_interval

    def mark_snapshot(self, now: float | None = None) -> None:
        self._last_snapshot = now or time.time()
        self.snapshots_written += 1
