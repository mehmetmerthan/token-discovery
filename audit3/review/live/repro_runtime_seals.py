"""What the traders' and rails' runtime seals stop, and what reaches around them.

Offline and unarmed throughout.  ``armed`` is never set to anything: the
reach-around is shown on ``rpc``, which the same seal guards
(EvmTrader.SEALED = ("armed", "rails", "rpc", "_sealed")), swapping one inert
dummy for another.  That ``armed`` is the same kind of slot descriptor is
shown by type, not by writing it.

Run:  venv/Scripts/python.exe -B audit3/review/live/repro_runtime_seals.py
"""

from __future__ import annotations

import copy
import dataclasses
import pickle
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.live.credentials import KuCoinCredentials  # noqa: E402
from arbsim.live.evm_trade import EvmTrader  # noqa: E402
from arbsim.live.kucoin_trade import KuCoinTrader  # noqa: E402
from arbsim.live.safety import SafetyRails  # noqa: E402
from arbsim.live.wallet import Wallet  # noqa: E402

WATCH = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"  # Hardhat #0 address, public
HARDHAT_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # public test key


class InertRpc:
    """Answers nothing; exists only to be an object."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"InertRpc({self.name})"


def line(label: str, value: object) -> None:
    print(f"  {label:<62} {value}")


def main() -> int:
    print("EvmTrader (unarmed, watch-only wallet, inert rpc)")
    trader = EvmTrader(rpc=InertRpc("A"), wallet=Wallet(address=WATCH), armed=False)
    try:
        trader.rpc = InertRpc("B")
        line("plain assignment trader.rpc = B", "ALLOWED")
    except AttributeError as exc:
        line("plain assignment trader.rpc = B", f"refused ({exc})")
    try:
        EvmTrader.__init__(trader, InertRpc("B"), Wallet(address=WATCH))
        line("re-running __init__ on the object", "ALLOWED")
    except AttributeError as exc:
        line("re-running __init__ on the object", f"refused ({exc})")
    line("type(EvmTrader.__dict__['rpc'])", type(EvmTrader.__dict__["rpc"]).__name__)
    line("type(EvmTrader.__dict__['armed'])", type(EvmTrader.__dict__["armed"]).__name__)
    EvmTrader.__dict__["rpc"].__set__(trader, InertRpc("B"))
    line("slot descriptor EvmTrader.rpc.__set__(trader, B) -> trader.rpc", trader.rpc)
    object.__setattr__(trader, "rpc", InertRpc("C"))
    line("object.__setattr__(trader, 'rpc', C) -> trader.rpc", trader.rpc)
    line("trader.armed (never touched)", trader.armed)

    duplicate = copy.copy(trader)
    line("copy.copy(trader): armed / _sealed carried over", (duplicate.armed, duplicate._sealed))
    try:
        duplicate.rpc = InertRpc("D")
        line("copy is sealed too (assign rpc on the copy)", "ALLOWED")
    except AttributeError:
        line("copy is sealed too (assign rpc on the copy)", "refused")
    rebuilt = dataclasses.replace(trader, rpc=InertRpc("E"))
    line("dataclasses.replace(trader, rpc=E) re-runs __post_init__; armed", rebuilt.armed)

    signer = EvmTrader(rpc=InertRpc("A"), wallet=Wallet(address=WATCH, _private_key=HARDHAT_KEY), armed=False)
    try:
        pickle.dumps(signer)
        line("pickle a trader whose wallet holds a key", "PICKLED")
    except TypeError as exc:
        line("pickle a trader whose wallet holds a key", f"refused ({exc})")

    print("\nKuCoinTrader (unarmed, dummy credentials, no session)")
    creds = KuCoinCredentials(key="DUMMYKEY0001", secret="dummy-secret", passphrase="dummy-pass")
    cex = KuCoinTrader(None, creds, armed=False)
    line("type(KuCoinTrader.__dict__['_armed'])", type(KuCoinTrader.__dict__["_armed"]).__name__)
    line("'armed' is a property with a setter?", KuCoinTrader.__dict__["armed"].fset is not None)
    try:
        cex.rails = object()
        line("plain assignment cex.rails = x", "ALLOWED")
    except AttributeError as exc:
        line("plain assignment cex.rails = x", f"refused ({exc})")
    KuCoinTrader.__dict__["rails"].__set__(cex, None)
    line("slot descriptor KuCoinTrader.rails.__set__(cex, None)", "accepted (no error)")
    line("cex.armed (never touched)", cex.armed)

    print("\nSafetyRails (unarmed, temporary directory)")
    with tempfile.TemporaryDirectory() as scratch:
        rails = SafetyRails(Path(scratch), armed=False)
        line("type(SafetyRails.__dict__['armed'])", type(SafetyRails.__dict__["armed"]).__name__)
        sealed = ("armed", "_sealed")
        line("attributes the rails seal", sealed)
        rails.max_trade_usd = 1e9
        rails.max_daily_notional_usd = 1e12
        rails.max_open_positions = 10**6
        rails.max_daily_loss_usd = 1e12
        rails.max_orders_per_day = 10**9
        line("caps after plain assignment (not sealed)",
             (rails.max_trade_usd, rails.max_open_positions, rails.max_orders_per_day))
        rails.check(5e8, kind="swap", rehearsal=True)
        line("rails.check($500,000,000 swap, rehearsal) after raising the caps", "passed")
        rails._halted_reason = "audit log unwritable: simulated"
        halted_before = rails.is_halted()
        rails._halted_reason = ""
        line("in-memory halt (no KILL file) cleared by assignment", (halted_before[0], rails.is_halted()[0]))
        line("rails.armed (never touched)", rails.armed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
