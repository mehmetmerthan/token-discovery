"""What our own fills took from the book, so the next tick cannot take it again.

The engine walks a fresh level-2 snapshot every cycle.  A real fill removes
the resting orders it hits; a simulated one removes nothing, so if nobody
else trades, the same order is there six seconds later and is eaten again.
In the 16.8-hour run 133 of AKE's 273 trades and 110 of COQ's 300 were
same-direction follow-ups one or two cycles after the previous fill, and
they carried half of those routes' profit.  Some of that is real refill --
AKE-USDT's sequence advances about 330 times a second -- and some is the
same order counted twice.  Nothing in the engine could tell which.

This keeps, per market and side of the book, the price levels our fills
consumed and how much of each.  Before the bot prices the next cycle, the
fresh snapshot is reduced by those quantities wherever the level still
stands.  Two rules err deliberately toward refusing money:

* an entry is forgotten only when its level has left the snapshot (someone
  else filled it, or it was pulled) or when the level has grown past the
  size we saw after the memory window -- a maker re-posted.  A level that
  still sits at exactly the size we saw is the same order, however long it
  sits there: the 24-hour run found 40 such levels still there two
  minutes later and, under a time-only expiry, ate them again.  A level
  that shrank was touched by someone else, and what is left is still
  treated as the order we took from;
* while the venue's sequence number has not moved since our fill, the
  snapshot *is* the book we already traded against, and the market is
  refused outright rather than reduced.

Every remembered level is classified as it goes: gone, refilled, or held
unchanged past the window.  Those counts are what let a run say whether
the books it trades against churn or sit.

Memory is per bot.  Two routes on the same token can still take the same
level in the same cycle, which is consistent with the per-route capital
framing in :mod:`arbsim.sim.portfolio`: each route answers "what would a
system dedicated to this token have earned".
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..core.orderbook import Fill, Level, OrderBook


@dataclass
class ConsumedLevel:
    """One price level a fill of ours took from, and how much."""

    price: float
    quantity: float
    filled_at: float
    sequence: int
    size_seen: float
    """The level's size when we took from it, to recognise a refill."""
    held: bool = False
    """Already counted as held unchanged past the window."""


@dataclass
class BookMemory:
    """Per-market record of the liquidity our fills have already used."""

    ttl_seconds: float = 120.0
    """After this long a level that has grown is new liquidity and is
    forgotten; a level that has not grown is kept for as long as it sits."""
    gone: int = 0
    """Levels that left the book."""
    refilled: int = 0
    """Levels that grew past the size we saw after the window: re-posted."""
    held_unchanged: int = 0
    """Levels still sitting past the window at no more than the size we saw."""
    _levels: dict[tuple[str, str], list[ConsumedLevel]] = field(default_factory=dict)
    _last_sequence: dict[str, int] = field(default_factory=dict)

    def record(
        self, symbol: str, book_side: str, fill: Fill, now: float, book: OrderBook
    ) -> None:
        """Remember what ``fill`` took from ``book_side`` of ``book``.

        ``book_side`` is the side of the *book* consumed -- ``asks`` when we
        bought, ``bids`` when we sold -- which is the opposite vocabulary
        to :meth:`OrderBook.quote_notional_available_at_or_better`, whose
        ``side`` is our own order's.
        """
        if fill.is_empty or not fill.consumed:
            return
        levels = book.asks if book_side == "asks" else book.bids
        entries = self._levels.setdefault((symbol, book_side), [])
        for price, quantity in fill.consumed:
            seen = _size_at(levels, price)
            entries.append(
                ConsumedLevel(
                    price=price,
                    quantity=quantity,
                    filled_at=now,
                    sequence=book.sequence,
                    size_seen=seen if seen is not None else quantity,
                )
            )
        if book.sequence > 0:
            self._last_sequence[symbol] = book.sequence

    def unchanged_since_fill(self, book: OrderBook) -> bool:
        """True when the snapshot is the very book our last fill came from."""
        if book.sequence <= 0:
            return False
        return self._last_sequence.get(book.symbol) == book.sequence

    def effective(self, book: OrderBook, now: float) -> OrderBook:
        """The snapshot with our remembered fills removed from it."""
        asks_taken = self._taken(book, "asks", now)
        bids_taken = self._taken(book, "bids", now)
        return book.less(asks_taken, bids_taken)

    def remembered(self, symbol: str) -> int:
        return sum(
            len(entries)
            for (owner, _), entries in self._levels.items()
            if owner == symbol
        )

    def _taken(self, book: OrderBook, book_side: str, now: float) -> dict[float, float]:
        key = (book.symbol, book_side)
        entries = self._levels.get(key)
        if not entries:
            return {}
        levels = book.asks if book_side == "asks" else book.bids
        kept: list[ConsumedLevel] = []
        taken: dict[float, float] = {}
        for entry in entries:
            size_now = _size_at(levels, entry.price)
            if size_now is None:
                self.gone += 1
                continue
            if now - entry.filled_at > self.ttl_seconds:
                if size_now > entry.size_seen * (1.0 + 1e-9):
                    self.refilled += 1
                    continue
                if not entry.held:
                    entry.held = True
                    self.held_unchanged += 1
            kept.append(entry)
            taken[entry.price] = taken.get(entry.price, 0.0) + entry.quantity
        if kept:
            self._levels[key] = kept
        else:
            del self._levels[key]
        return taken


def _size_at(levels: tuple[Level, ...], price: float) -> float | None:
    for level in levels:
        if math.isclose(level.price, price, rel_tol=1e-12, abs_tol=0.0):
            return level.size
    return None
