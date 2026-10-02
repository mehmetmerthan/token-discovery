"""The limits that stand between a bug and someone's money.

Everything else in this package exists to place orders.  This module exists
to stop it, and it is written first deliberately: the simulator lost a run
to an undeclared dependency, a day to a pooled average, and several to
artefacts that looked like profit.  None of those cost anything.  The same
class of mistake in ``arbsim.live`` costs money, so the constraints are not
advisory and they are not configurable at runtime.

Four independent things have to agree before an order goes out:

*Arming* -- live mode is off unless explicitly switched on, and the switch
is a command-line flag plus credentials, never a config file.  A default
that trades is a default that trades by accident.

*Caps* -- per trade, per day, and on open exposure.  Checked against what
has actually been recorded, not against what the caller believes.

*The kill switch* -- a file on disk.  Deleting a process is racy and
stopping a loop needs the loop to be responsive; a file can be created from
another window, by a cron job, or by a person who is worried, and it is
checked before every single order.

*Reconciliation* -- what we think we hold against what the venue says.  A
divergence means our model of the world is wrong, and placing orders
against a wrong model is how small bugs become large ones.

The audit log is written *before* an action, not after.  A crash between
the write and the order leaves a record of intent, which is recoverable; a
crash between the order and the write leaves an untracked position, which
is not.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

logger = logging.getLogger(__name__)

KILL_FILE = "KILL"
"""Create this file in the live directory to halt trading immediately."""

EXPOSURE_FILE = "exposure.json"
"""The rails' books, rewritten after every change and read back on start.

A restart used to forget the day's notional, its order count and its
losses -- only the KILL file survived -- so a crash handed the bot a fresh
daily budget and a clean loss record.  Delete or edit this file only by
hand, and only after reconciling both venues.
"""

SWAP = "swap"
APPROVAL = "approval"
HEDGE = "hedge"
CANCEL = "cancel"
TRANSFER = "transfer"
KINDS = (SWAP, APPROVAL, HEDGE, CANCEL, TRANSFER)
"""What a transaction or order does to the books.

A *swap* opens a position and spends notional.  An *approval* spends gas
and nothing else: it counts toward the day's transactions, but it is not a
position, and letting it take the open-position slot refused the very swap
it was sent to enable.  A *hedge* is the exchange order that closes the
position a swap opened: it is capped per order and per day on the
exchange's own notional, but it cannot be refused for the position it is
closing.  A *cancel* is a zero-value transfer to ourselves at the nonce of
a transaction that is stuck: once mined, the stuck one never can be.  It
is how a halted bot takes back a swap whose outcome is unknown, so the halt
and the limits that exist to stop new risk do not stop it; arming does.
A *transfer* moves the system's own funds between its own venues -- KuCoin
to the wallet (a withdrawal) or back (a deposit): it opens no position and
spends no trading notional, so it is capped on its own (``max_transfer_usd``)
and counts toward the day's orders; the halt, arming and the loss limit bind
it like a swap.
"""

HEDGE_CAP_TOLERANCE = 0.05
"""How far a hedge may run over the per-trade cap.

A hedge closes the position its swap opened under the cap, sized from what
the swap delivered and priced at the decided price plus the limit margin,
so it can land a little above the swap's own notional.  Refusing it for
that would turn a capped trade into an unhedged one.  Five percent covers
the margin (at most one percent) and a favourable fill; a hedge further
over than that is a sizing bug worth stopping for.
"""


LOCK_FILE = "live.lock"
"""Held by the one process that may trade from a live directory."""


class TradingHalted(RuntimeError):
    """Trading stopped and must not resume without human action."""


class LiveDirectoryBusy(RuntimeError):
    """Another process holds the live directory, or left its lock behind."""


class LiveLock:
    """One trading process per live directory, for that process's whole life.

    The rails' books are one file rewritten whole.  Two processes on one
    directory -- ``live_once`` in two terminals, one per direction -- each
    passed ``max_open_positions=1`` and each booked its swap over the other's,
    so the books showed one open position with two swaps out.  The lock is a
    file created with ``O_CREAT | O_EXCL``, which only one process can win,
    and removed when the holder exits.  A lock left behind by a process that
    died is reported, never broken: whether that process sent anything is
    exactly what a human has to check first.
    """

    def __init__(self, directory: Path | str) -> None:
        self.path = Path(directory) / LOCK_FILE
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self) -> "LiveLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                holder = self.path.read_text(encoding="utf-8").strip() or "no details"
            except OSError:
                holder = "unreadable"
            raise LiveDirectoryBusy(
                f"{self.path} is held ({holder}): another live process is using this "
                "directory, or one stopped without removing it. If none is running, "
                "check both venues with live_status first, then delete the file by hand"
            ) from None
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"pid": os.getpid(), "since": time.strftime("%Y-%m-%d %H:%M:%S")})
            )
        self._held = True
        return self

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass

    def __enter__(self) -> "LiveLock":
        return self.acquire()

    def __exit__(self, *exc_info: object) -> None:
        self.release()


class LimitBreached(RuntimeError):
    """A cap would have been exceeded; this order is refused."""


@dataclass
class Exposure:
    """What has been committed so far, as recorded rather than believed."""

    notional_today_usd: float = 0.0
    cex_notional_today_usd: float = 0.0
    """The exchange side's own daily notional: every hedge order sent."""
    open_positions: int = 0
    realised_pnl_usd: float = 0.0
    """Today's realised P&L. The daily loss limit reads it, so it rolls
    with the day; the positions it came from do not."""
    orders_placed: int = 0
    """Every transaction and order sent today, approvals included."""
    day: str = ""

    def roll_if_new_day(self, now: float) -> bool:
        """Start a new day's budget. Open positions carry over: a position
        held at midnight is still held."""
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        # Forward only: a clock stepped back across midnight must not hand
        # back a day's budget or wipe the day's losses. ISO dates compare
        # correctly as text.
        if self.day and today <= self.day:
            return False
        self.day = today
        self.notional_today_usd = 0.0
        self.cex_notional_today_usd = 0.0
        self.orders_placed = 0
        self.realised_pnl_usd = 0.0
        return True

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Exposure":
        """Rebuild from a saved record, refusing one that is not ours.

        Unknown keys are ignored so a newer record still loads; a missing
        or mistyped known key raises, because a guessed zero is exactly
        the fresh budget this file exists to prevent.
        """
        if not isinstance(data, dict):
            raise ValueError(f"exposure record is not an object: {data!r}")
        values = {}
        for spec in fields(cls):
            if spec.name not in data:
                raise ValueError(f"exposure record has no {spec.name!r}")
            raw = data[spec.name]
            if spec.name == "day":
                if not isinstance(raw, str):
                    raise ValueError("exposure record has a non-text day")
                values[spec.name] = raw
            elif spec.name in ("open_positions", "orders_placed"):
                if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                    raise ValueError(f"exposure record has a bad {spec.name!r}: {raw!r}")
                values[spec.name] = raw
            else:
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    raise ValueError(f"exposure record has a bad {spec.name!r}: {raw!r}")
                values[spec.name] = float(raw)
        return cls(**values)


@dataclass(slots=True)
class SafetyRails:
    """Every limit an order must clear, and the record it is checked against.

    ``armed`` is the master switch.  While it is false the caller may run
    the entire decision path and will be refused at the final step, which
    is what makes a dry run a faithful rehearsal rather than a different
    code path.

    Slots, so ``vars(rails)`` has no ``__dict__`` to write ``armed`` through.

    The books on disk are the books: they are read again before every check
    and every booking, so a second process on the same directory cannot
    work from a copy it read at start and then overwrite the first one's
    orders.  That narrows the race; ``LiveLock`` closes it, and a process
    that trades holds it for its whole life.
    """

    directory: Path
    armed: bool = False
    max_trade_usd: float = 50.0
    max_daily_notional_usd: float = 500.0
    max_open_positions: int = 1
    max_daily_loss_usd: float = 25.0
    max_orders_per_day: int = 100
    max_transfer_usd: float = 250.0
    """The largest single movement of our own funds between the venues."""
    exposure: Exposure = field(default_factory=Exposure)
    _halted_reason: str = ""
    audit_path: Path = field(init=False, repr=False, compare=False, default=None)
    exposure_path: Path = field(init=False, repr=False, compare=False, default=None)
    _sealed: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.audit_path = self.directory / "audit.jsonl"
        self.exposure_path = self.directory / EXPOSURE_FILE
        self._load_exposure()
        # Arming is the rails' master switch, and like the traders' it is
        # decided once: a plain field could be flipped by any holder.
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if name in ("armed", "_sealed") and getattr(self, "_sealed", False):
            raise AttributeError(f"{name} is decided at construction and cannot be changed")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if name in ("armed", "_sealed"):
            raise AttributeError(f"{name} is decided at construction and cannot be removed")
        object.__delattr__(self, name)

    # -- the books ----------------------------------------------------------

    def _load_exposure(self) -> None:
        """Read the saved books, or refuse to trade on unknown ones.

        Called at start and again before every check and booking, so what
        is checked is what is on disk, not a copy another process has since
        moved past.  No file means a first start. A file that cannot be read means we do
        not know what is open or what today has cost, and starting from
        zero would be believing the most convenient answer, so it halts.
        """
        if not self.exposure_path.exists():
            return
        try:
            data = json.loads(self.exposure_path.read_text(encoding="utf-8"))
            self.exposure = Exposure.from_dict(data)
        except (OSError, ValueError) as exc:
            self._halted_reason = f"exposure record unreadable: {exc}"
            logger.error("TRADING HALTED: %s", self._halted_reason)

    def _save_exposure(self) -> bool:
        """Write the books atomically: a crash mid-write leaves the old file.

        An unwritable record halts, for the same reason an unwritable audit
        log does: a restart would come back believing a fresh budget.
        """
        temporary = self.exposure_path.with_name(EXPOSURE_FILE + ".tmp")
        try:
            temporary.write_text(json.dumps(self.exposure.as_dict()), encoding="utf-8")
            os.replace(temporary, self.exposure_path)
        except OSError as exc:
            logger.error("exposure write failed: %s", exc)
            self._halted_reason = f"exposure record unwritable: {exc}"
            return False
        return True

    def _roll(self, now: float | None = None) -> None:
        if self.exposure.roll_if_new_day(now or time.time()):
            self._save_exposure()

    # -- the switch ---------------------------------------------------------

    @property
    def kill_path(self) -> Path:
        return self.directory / KILL_FILE

    def halt(self, reason: str) -> None:
        """Stop trading and leave a marker that survives a restart.

        Writing the file rather than only setting a flag is deliberate: a
        process that halts itself and is then restarted by a supervisor
        would otherwise resume straight into whatever caused the halt.
        """
        self._halted_reason = reason
        try:
            self.kill_path.write_text(
                f"halted {time.strftime('%Y-%m-%d %H:%M:%S')}: {reason}\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.error("could not write kill file: %s", exc)
        self.record("halt", {"reason": reason})
        logger.error("TRADING HALTED: %s", reason)

    def is_halted(self) -> tuple[bool, str]:
        if self._halted_reason:
            return True, self._halted_reason
        if self.kill_path.exists():
            try:
                return True, self.kill_path.read_text(encoding="utf-8").strip()
            except OSError:
                return True, "kill file present"
        return False, ""

    # -- the gate -----------------------------------------------------------

    def check(
        self,
        notional_usd: float,
        now: float | None = None,
        *,
        approval: bool = False,
        kind: str | None = None,
        rehearsal: bool = False,
        after_orders: int = 0,
        closing: bool = False,
    ) -> None:
        """Raise unless this order may be placed. Order of checks matters.

        The kill switch is read first so a halt takes effect even when the
        caller's own accounting is wrong, and arming is checked before the
        caps so a dry run reports "not armed" rather than a cap that it
        would also have failed.  The loss limit and the day's transaction
        count bind every kind; the notional caps bind swaps and hedges; the
        open-position limit binds only what opens a position.  A cancel is
        the one exception, judged before the halt and on arming alone: it
        takes back a transaction already sent, and a halt is when it is due.

        A hedge that closes a swap already settled (``closing``) passes the
        halt and the loss limit too, like a cancel: a halt stops new
        positions, and refusing this order would leave the settled swap as
        one.  The operator's KILL file, created while a cycle ran, refused
        exactly that hedge and left the swap unhedged (review, 2026-09-29).
        Arming, the day's order count and the caps still bind it.

        ``rehearsal`` runs every check but arming, so an unarmed dry run is
        refused exactly where the armed run would be.  ``after_orders``
        judges the order as if that many more had already gone out today:
        a cycle checks its hedge before its swap, and the swap will have
        used one of the day's orders by the time the hedge is sent.
        """
        kind = kind or (APPROVAL if approval else SWAP)
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if closing and kind != HEDGE:
            raise ValueError(f"only a hedge closes a settled swap, not a {kind}")
        if kind == CANCEL:
            # Read before the halt: a cancel is the tool a halt calls for.
            if not self.armed and not rehearsal:
                raise LimitBreached("live trading is not armed")
            return
        self._load_exposure()
        if not closing:
            halted, reason = self.is_halted()
            if halted:
                raise TradingHalted(reason or "halted")

        if not self.armed and not rehearsal:
            raise LimitBreached("live trading is not armed")

        self._roll(now)

        # A loss cap that only refuses the next order is not a loss cap: the
        # point is to stop, so breaching it halts rather than declines.
        if not closing and -self.exposure.realised_pnl_usd >= self.max_daily_loss_usd:
            self.halt(
                f"daily loss ${-self.exposure.realised_pnl_usd:,.2f} reached the "
                f"${self.max_daily_loss_usd:,.2f} limit"
            )
            raise TradingHalted("daily loss limit")
        placed = self.exposure.orders_placed + max(0, after_orders)
        if placed >= self.max_orders_per_day:
            raise LimitBreached(
                f"{placed} orders today, limit {self.max_orders_per_day}"
            )

        if kind == APPROVAL:
            # A token approval spends gas, not notional, so the per-trade
            # and daily notional caps do not apply to it; the kill switch,
            # arming, the loss limit and the transaction count above do.
            return

        if notional_usd <= 0:
            raise LimitBreached(f"non-positive notional {notional_usd}")
        if kind == TRANSFER:
            if notional_usd > self.max_transfer_usd:
                raise LimitBreached(
                    f"a ${notional_usd:,.2f} transfer exceeds the ${self.max_transfer_usd:,.2f} "
                    "per-transfer cap"
                )
            return
        cap = self.max_trade_usd * (1.0 + HEDGE_CAP_TOLERANCE if kind == HEDGE else 1.0)
        if notional_usd > cap:
            raise LimitBreached(
                f"${notional_usd:,.2f} exceeds the ${self.max_trade_usd:,.2f} "
                "per-trade cap"
            )
        if kind == HEDGE:
            # The exchange side has its own day: a hedge is the same money
            # as its swap, but it is a second venue's order and a sizing bug
            # there must be bounded there.
            projected = self.exposure.cex_notional_today_usd + notional_usd
            if projected > self.max_daily_notional_usd * (1.0 + HEDGE_CAP_TOLERANCE):
                raise LimitBreached(
                    f"${projected:,.2f} on the exchange would exceed the daily "
                    f"notional cap of ${self.max_daily_notional_usd:,.2f}"
                )
            return
        if self.exposure.open_positions >= self.max_open_positions:
            raise LimitBreached(
                f"{self.exposure.open_positions} position(s) already open, "
                f"limit {self.max_open_positions}"
            )
        projected = self.exposure.notional_today_usd + notional_usd
        if projected > self.max_daily_notional_usd:
            raise LimitBreached(
                f"${projected:,.2f} would exceed the daily notional cap of "
                f"${self.max_daily_notional_usd:,.2f}"
            )

    # -- the record ---------------------------------------------------------

    def record(self, event: str, payload: dict) -> bool:
        """Append to the audit log, flushed to disk; True if it was written.

        Called *before* the action it describes. A crash between this and
        the order leaves a record of intent; the reverse leaves an
        untracked position.  A caller about to send must not send when
        this returns False.
        """
        line = {"t": round(time.time(), 3), "event": event, **payload}
        try:
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, default=str) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except (OSError, TypeError, ValueError) as exc:
            # An unwritable audit log means we cannot account for what we
            # are about to do, which is itself a reason to stop.
            logger.error("audit write failed: %s", exc)
            self._halted_reason = f"audit log unwritable: {exc}"
            return False
        return True

    def note_order(self, notional_usd: float, kind: str = SWAP) -> bool:
        """Book a transaction or order at the moment it is sent; True if the
        books reached the disk.

        Called before the broadcast, so a send whose outcome is never
        learned is still on the books.  Only a swap opens a position.  A
        caller about to send must not send when this returns False: a
        restart would come back without this order on the books.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        self._load_exposure()
        self._roll()
        self.exposure.orders_placed += 1
        if kind == SWAP:
            self.exposure.notional_today_usd += notional_usd
            self.exposure.open_positions += 1
        elif kind == HEDGE:
            self.exposure.cex_notional_today_usd += notional_usd
        return self._save_exposure()

    def note_settled(self, pnl_usd: float) -> None:
        """Close one position at its realised P&L.

        Called by the cycle once both legs are confirmed, or once the swap
        is known to have reverted, with what the venues report rather than
        what was decided.  It is the only thing that frees a position.
        """
        self._load_exposure()
        self._roll()
        self.exposure.realised_pnl_usd += pnl_usd
        self.exposure.open_positions = max(0, self.exposure.open_positions - 1)
        self._save_exposure()

    def note_pnl(self, pnl_usd: float) -> None:
        """Book a cost that belongs to no position, such as a mined approval
        whose swap was then refused."""
        self._load_exposure()
        self._roll()
        self.exposure.realised_pnl_usd += pnl_usd
        self._save_exposure()


def reconcile(
    expected: dict[str, float],
    actual: dict[str, float],
    tolerance: float = 0.02,
) -> list[str]:
    """Differences between what we think we hold and what the venue says.

    Returns a human-readable list, empty when everything agrees.  A relative
    tolerance absorbs dust and rounding; anything larger means our model of
    our own position is wrong, and trading on a wrong model is how a small
    bug becomes a large one.

    Relative to each balance, so it is no check of one cycle: 2% of a
    $4,000 account passes a whole missing $50 hedge.  A cycle is reconciled
    with ``once.reconcile_cycle``, whose tolerances are absolute and sized to
    the cycle.
    """
    problems: list[str] = []
    for asset in sorted(set(expected) | set(actual)):
        want = expected.get(asset, 0.0)
        have = actual.get(asset, 0.0)
        scale = max(abs(want), abs(have), 1e-9)
        if abs(want - have) / scale > tolerance:
            problems.append(
                f"{asset}: expected {want:.8g}, venue reports {have:.8g}"
            )
    return problems
