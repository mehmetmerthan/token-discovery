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
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

KILL_FILE = "KILL"
"""Create this file in the live directory to halt trading immediately."""


class TradingHalted(RuntimeError):
    """Trading stopped and must not resume without human action."""


class LimitBreached(RuntimeError):
    """A cap would have been exceeded; this order is refused."""


@dataclass
class Exposure:
    """What has been committed so far, as recorded rather than believed."""

    notional_today_usd: float = 0.0
    open_positions: int = 0
    realised_pnl_usd: float = 0.0
    orders_placed: int = 0
    day: str = ""

    def roll_if_new_day(self, now: float) -> None:
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.day != today:
            self.day = today
            self.notional_today_usd = 0.0
            self.orders_placed = 0


@dataclass
class SafetyRails:
    """Every limit an order must clear, and the record it is checked against.

    ``armed`` is the master switch.  While it is false the caller may run
    the entire decision path and will be refused at the final step, which
    is what makes a dry run a faithful rehearsal rather than a different
    code path.
    """

    directory: Path
    armed: bool = False
    max_trade_usd: float = 50.0
    max_daily_notional_usd: float = 500.0
    max_open_positions: int = 1
    max_daily_loss_usd: float = 25.0
    max_orders_per_day: int = 100
    exposure: Exposure = field(default_factory=Exposure)
    _halted_reason: str = ""

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.audit_path = self.directory / "audit.jsonl"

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
        self, notional_usd: float, now: float | None = None, *, approval: bool = False
    ) -> None:
        """Raise unless this order may be placed. Order of checks matters.

        The kill switch is read first so a halt takes effect even when the
        caller's own accounting is wrong, and arming is checked before the
        caps so a dry run reports "not armed" rather than a cap that it
        would also have failed.
        """
        now = now or time.time()
        halted, reason = self.is_halted()
        if halted:
            raise TradingHalted(reason or "halted")

        if not self.armed:
            raise LimitBreached("live trading is not armed")

        self.exposure.roll_if_new_day(now)

        if approval:
            # A token approval spends gas, not notional, so the per-trade
            # and daily notional caps do not apply to it; the kill switch
            # and arming above do. Without this an armed system could never
            # approve its first trade.
            return

        if notional_usd <= 0:
            raise LimitBreached(f"non-positive notional {notional_usd}")
        if notional_usd > self.max_trade_usd:
            raise LimitBreached(
                f"${notional_usd:,.2f} exceeds the ${self.max_trade_usd:,.2f} "
                "per-trade cap"
            )
        if self.exposure.open_positions >= self.max_open_positions:
            raise LimitBreached(
                f"{self.exposure.open_positions} position(s) already open, "
                f"limit {self.max_open_positions}"
            )
        if self.exposure.orders_placed >= self.max_orders_per_day:
            raise LimitBreached(
                f"{self.exposure.orders_placed} orders today, "
                f"limit {self.max_orders_per_day}"
            )
        projected = self.exposure.notional_today_usd + notional_usd
        if projected > self.max_daily_notional_usd:
            raise LimitBreached(
                f"${projected:,.2f} would exceed the daily notional cap of "
                f"${self.max_daily_notional_usd:,.2f}"
            )
        # A loss cap that only refuses the next order is not a loss cap: the
        # point is to stop, so breaching it halts rather than declines.
        if -self.exposure.realised_pnl_usd >= self.max_daily_loss_usd:
            self.halt(
                f"daily loss ${-self.exposure.realised_pnl_usd:,.2f} reached the "
                f"${self.max_daily_loss_usd:,.2f} limit"
            )
            raise TradingHalted("daily loss limit")

    # -- the record ---------------------------------------------------------

    def record(self, event: str, payload: dict) -> None:
        """Append to the audit log, flushed immediately.

        Called *before* the action it describes. A crash between this and
        the order leaves a record of intent; the reverse leaves an
        untracked position.
        """
        line = {"t": round(time.time(), 3), "event": event, **payload}
        try:
            with self.audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line, default=str) + "\n")
                handle.flush()
        except (OSError, TypeError, ValueError) as exc:
            # An unwritable audit log means we cannot account for what we
            # are about to do, which is itself a reason to stop.
            logger.error("audit write failed: %s", exc)
            self._halted_reason = f"audit log unwritable: {exc}"

    def note_order(self, notional_usd: float) -> None:
        self.exposure.notional_today_usd += notional_usd
        self.exposure.orders_placed += 1
        self.exposure.open_positions += 1

    def note_settled(self, pnl_usd: float) -> None:
        self.exposure.realised_pnl_usd += pnl_usd
        self.exposure.open_positions = max(0, self.exposure.open_positions - 1)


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
