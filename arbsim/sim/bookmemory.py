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
stands.  Three rules err deliberately toward refusing money:

* a level that still stands keeps being reduced by what we took, however
  long it sits and whatever it does.  One that sits at exactly the size we
  saw is the same order: the 24-hour run found 40 such levels still there
  two minutes later and, under a time-only expiry, ate them again.  One
  that shrank was touched by someone else, and what is left is still the
  order we took from.  One that grew holds new liquidity, but only the
  growth is new: forgetting the whole level once it grew by a single token
  after the window handed back everything we had taken (the 2026-09-24
  audit: $259.43 taken where $2.06 remained);
* a level that leaves the snapshot may be the same order moved by its
  owner.  For ``relocation_seconds`` after it goes, a level that newly
  appears on the same side with exactly the size it last showed is taken
  to be that order, and what we took is subtracted there instead.  "Newly"
  means that price did not hold that size in the previous snapshot, so an
  order that moves onto a price another order has just left is still
  found, and so is one that blinks out for a snapshot and comes back at
  its own price (the analysers' signature rule catches both; the review of
  2026-09-24 found the engine let both be eaten again).  The match is
  one-to-one: one remembered level claims one new level.  The 2026-09-23
  re-scan found one bot's $2-9 POP ask, walked down a dead book a tick
  every ten seconds, eaten 86 times in half an hour by a memory keyed on
  price alone.  A followed order is followed for as long as it keeps
  reappearing, where the analyser drops it 300 s after the fill; that only
  refuses liquidity (POP: 12 trades against 13 on the final recording);
* while the venue's sequence number has not moved since a route's fill,
  the snapshot *is* the book that route already traded against, and the
  market is refused to it outright rather than reduced.  The refusal is
  per route: another route on the market that has not filled at that
  sequence prices the snapshot less what the first took, which is what
  the book would be.  Keyed by market alone, every KuCoin snapshot (they
  all carry a sequence) refused the second route in any tick the first
  had filled, and the reduced-book path ran only in tests.

Every remembered level is classified as it goes: gone, refilled, held
unchanged past the window, or relocated, each counted once per level we
took.  Those counts are what let a run say whether the books it trades
against churn, sit, or move.  How many times the followed orders moved is
counted apart (``relocation_hops``): one order on a maker's same-size grid
re-quoted for ten minutes is one level that moved a hundred times, and
counting hops as levels read as a hundred gone levels from one fill.

Memory is per market, and the engine shares it: one ``BookMemory`` per
exchange symbol, handed to every route that trades on it, as a token book
or as a bridge.  Per-bot memories let two routes on one market each take
the same resting order in the same cycle (TWT-USDT in runs/real1: a
triangular and a two-point trade selling into the same bids in one
second).  Routes are evaluated one after another and a route records its
fills as it settles, so the next route on the market prices the book less
what the first one took.  The counters above are therefore the market's,
not a route's; the report counts each market once.  A ``RouteBot`` built
on its own, outside the engine, still gets a private memory.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..core.orderbook import Fill, Level, OrderBook

SIZE_MATCH_TOLERANCE = 1e-9
"""Relative tolerance for "exactly the same size".

Both sizes are parsed from the venue's decimal strings, so a real match is
exact; the tolerance only absorbs float representation, and is tight enough
that a maker re-quoting a different amount is not mistaken for our order.
"""


@dataclass
class ConsumedLevel:
    """One price level a fill of ours took from, and how much."""

    price: float
    quantity: float
    filled_at: float
    sequence: int
    size_seen: float
    """The level's size when we took from it, to recognise a refill."""
    size_last: float = 0.0
    """The level's size the last time it was in a snapshot."""
    held: bool = False
    """Already counted as held unchanged past the window."""
    grown: bool = False
    """Already counted as refilled past the window."""
    vanished_at: float | None = None
    """When the level left the snapshot; ``None`` while it stands."""
    left: bool = False
    """Already counted as gone: it has left the snapshot at least once."""
    moved: bool = False
    """Already counted as relocated: found again at least once."""


@dataclass
class BookMemory:
    """Per-market record of the liquidity our fills have already used."""

    ttl_seconds: float = 120.0
    """After this long a level still standing is classified as refilled or
    held.  It keeps being reduced by what we took either way; the window
    only decides when the run starts counting what the books did."""
    relocation_seconds: float = 300.0
    """How long a level that left the book can reappear elsewhere as the
    same order.  The window ``scripts/analyse_blocks.py`` brackets with
    (``RELOCATION_WINDOW_S``); zero forgets a level the moment it leaves."""
    gone: int = 0
    """Levels we took from that left the book at least once."""
    refilled: int = 0
    """Levels that grew past the size we saw after the window: re-posted."""
    held_unchanged: int = 0
    """Levels still sitting past the window at no more than the size we saw."""
    relocated: int = 0
    """Levels we took from that left the book and reappeared with the same
    size, and were treated as the same order: each counted once."""
    relocation_hops: int = 0
    """Times a followed order was found again, every move counted."""
    _levels: dict[tuple[str, str], list[ConsumedLevel]] = field(default_factory=dict)
    _vanished: dict[tuple[str, str], list[ConsumedLevel]] = field(default_factory=dict)
    _prices: dict[tuple[str, str], tuple[tuple[float, float], ...]] = field(
        default_factory=dict
    )
    """``(price, size)`` on each side of the last snapshot seen, to tell a
    level that newly appeared from one that was already there."""
    _last_sequence: dict[tuple[str, str], int] = field(default_factory=dict)
    """The sequence of each route's last fill, by ``(symbol, owner)``."""

    def record(
        self,
        symbol: str,
        book_side: str,
        fill: Fill,
        now: float,
        book: OrderBook,
        owner: str = "",
    ) -> None:
        """Remember what ``fill`` took from ``book_side`` of ``book``.

        ``book_side`` is the side of the *book* consumed -- ``asks`` when we
        bought, ``bids`` when we sold -- which is the opposite vocabulary
        to :meth:`OrderBook.quote_notional_available_at_or_better`, whose
        ``side`` is our own order's.  ``owner`` is the route that filled,
        for the sequence refusal.
        """
        if fill.is_empty or not fill.consumed:
            return
        levels = book.asks if book_side == "asks" else book.bids
        entries = self._levels.setdefault((symbol, book_side), [])
        for price, quantity in fill.consumed:
            seen = _size_at(levels, price)
            size = seen if seen is not None else quantity
            entries.append(
                ConsumedLevel(
                    price=price,
                    quantity=quantity,
                    filled_at=now,
                    sequence=book.sequence,
                    size_seen=size,
                    size_last=size,
                )
            )
        self._prices[(symbol, book_side)] = _signature(levels)
        if book.sequence > 0:
            self._last_sequence[(symbol, owner)] = book.sequence

    def unchanged_since_fill(self, book: OrderBook, owner: str = "") -> bool:
        """True when the snapshot is the very book ``owner``'s last fill
        on this market came from."""
        if book.sequence <= 0:
            return False
        return self._last_sequence.get((book.symbol, owner)) == book.sequence

    def effective(self, book: OrderBook, now: float) -> OrderBook:
        """The snapshot with our remembered fills removed from it."""
        asks_taken = self._taken(book, "asks", now)
        bids_taken = self._taken(book, "bids", now)
        return book.less(asks_taken, bids_taken)

    def holds(self, symbol: str) -> bool:
        """Whether anything our fills took on this market is still followed:
        a market with nothing remembered is its snapshot as it stands."""
        return any(
            key[0] == symbol and entries
            for store in (self._levels, self._vanished)
            for key, entries in store.items()
        )

    def remembered(self, symbol: str) -> int:
        """Levels currently standing in the book that we are reducing."""
        return sum(
            len(entries)
            for (owner, _), entries in self._levels.items()
            if owner == symbol
        )

    def _taken(self, book: OrderBook, book_side: str, now: float) -> dict[float, float]:
        key = (book.symbol, book_side)
        levels = book.asks if book_side == "asks" else book.bids
        previous = self._prices.get(key)
        self._prices[key] = _signature(levels)
        entries = self._levels.get(key, [])
        pending = [
            entry
            for entry in self._vanished.get(key, [])
            if now - (entry.vanished_at or now) <= self.relocation_seconds
        ]
        if not entries and not pending:
            self._vanished.pop(key, None)
            return {}

        kept: list[ConsumedLevel] = []
        for entry in entries:
            size_now = _size_at(levels, entry.price)
            if size_now is None:
                if not entry.left:
                    entry.left = True
                    self.gone += 1
                entry.vanished_at = now
                pending.append(entry)
                continue
            entry.size_last = size_now
            if now - entry.filled_at > self.ttl_seconds:
                if size_now > entry.size_seen * (1.0 + 1e-9):
                    if not entry.grown:
                        entry.grown = True
                        self.refilled += 1
                elif not entry.held:
                    entry.held = True
                    self.held_unchanged += 1
            kept.append(entry)

        if pending and self.relocation_seconds > 0:
            kept.extend(self._relocate(pending, levels, previous, now))
            pending = [entry for entry in pending if entry.vanished_at is not None]
        else:
            pending = []

        taken: dict[float, float] = {}
        for entry in kept:
            taken[entry.price] = taken.get(entry.price, 0.0) + entry.quantity
        if kept:
            self._levels[key] = kept
        else:
            self._levels.pop(key, None)
        if pending:
            self._vanished[key] = pending
        else:
            self._vanished.pop(key, None)
        return taken

    def _relocate(
        self,
        pending: list[ConsumedLevel],
        levels: tuple[Level, ...],
        previous: tuple[tuple[float, float], ...] | None,
        now: float,
    ) -> list[ConsumedLevel]:
        """Rebind vanished levels to new levels that are the same order moved.

        A candidate is a level whose price did not hold that size in the
        previous snapshot of this side: one that was already standing while
        ours was there is someone else's.  The entry's own price is a
        candidate too, for an order that left for a snapshot and came back
        where it was.  Entries that vanished from the same price are one order
        (two fills can take from one level) and move together; any other
        entry cannot claim a level already claimed.  The most recent
        disappearance is matched first, so an order walked down the book
        follows its latest price.
        """
        fresh = [
            level
            for level in levels
            if previous is None or not _level_in(previous, level)
        ]
        if not fresh:
            return []
        claimed: dict[float, float] = {}
        moved: list[ConsumedLevel] = []
        for entry in sorted(pending, key=lambda item: -(item.vanished_at or now)):
            origin = entry.price
            sizes = (entry.size_last, entry.size_seen)
            for level in fresh:
                if not any(
                    math.isclose(level.size, size, rel_tol=SIZE_MATCH_TOLERANCE, abs_tol=0.0)
                    for size in sizes
                ):
                    continue
                owner = claimed.get(level.price)
                if owner is not None and not math.isclose(
                    owner, origin, rel_tol=1e-12, abs_tol=0.0
                ):
                    continue
                if owner is None:
                    claimed[level.price] = origin
                    self.relocation_hops += 1
                if not entry.moved:
                    entry.moved = True
                    self.relocated += 1
                entry.price = level.price
                entry.size_last = level.size
                entry.vanished_at = None
                moved.append(entry)
                break
        return moved


def _size_at(levels: tuple[Level, ...], price: float) -> float | None:
    for level in levels:
        if math.isclose(level.price, price, rel_tol=1e-12, abs_tol=0.0):
            return level.size
    return None


def _signature(levels: tuple[Level, ...]) -> tuple[tuple[float, float], ...]:
    return tuple((level.price, level.size) for level in levels)


def _level_in(previous: tuple[tuple[float, float], ...], level: Level) -> bool:
    """Whether ``level``'s price held the same size in ``previous``."""
    return any(
        math.isclose(level.price, price, rel_tol=1e-12, abs_tol=0.0)
        and math.isclose(level.size, size, rel_tol=SIZE_MATCH_TOLERANCE, abs_tol=0.0)
        for price, size in previous
    )
