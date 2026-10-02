"""The multi-route system's transfers: list them, and close one the owner has looked up by hand.

    python -m scripts.multi_transfers                        # the open ones, then the last 20
    python -m scripts.multi_transfers --all
    python -m scripts.multi_transfers --resolve 3f9c1a2b --as credited --note "in the wallet, tx 0xab.. block 1234"

A transfer of unknown fate (``uncertain``) halts the trader and keeps its
currency from moving again: nothing is ever sent twice.  Look it up first --
KuCoin's withdrawal history (its remark is ``arbsim`` and the first 12
characters of the id) or deposit history, or the chain by its transaction
hash -- then close it here as ``credited`` (the money arrived) or ``failed``
(it never left), with a note saying how you know.  Then clear the halt
(``docs/live-runbook.md``, "Clearing a halt"): a deposit's transaction is in
the audit log, so ``python -m scripts.live_status --live-dir runs/multi/live
--resolve 0x<its hash> --note "..."``; then delete ``runs/multi/live/KILL``.

Local only: it reads and writes the state file; it sends nothing anywhere.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.multi.store import Store  # noqa: E402
from arbsim.multi.transfers import CREDITED, FAILED, OPEN, PLANNED, SENDING, UNCERTAIN  # noqa: E402

RESOLVABLE = (UNCERTAIN, PLANNED, SENDING)
"""Records whose fate only the owner can settle: never answered, or stopped
before an answer was written.  Sent and confirmed ones are followed by the
trader itself."""


def line(t: dict) -> str:
    when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(float(t.get("created_at") or 0)))
    out = (f"  {t['id'][:8]}  {when}  {t['kind']:<8} {t['amount']:>14} {t['currency']:<6} ${float(t['usd']):>8,.2f}  "
           f"{t['status']:<10} remark {t.get('remark') or '-'}")
    if t.get("kucoin_id"):
        out += f"  kucoin {t['kucoin_id']}"
    if t.get("tx_hash"):
        out += f"  tx {t['tx_hash']}"
    if t.get("fee"):
        out += f"  fee {t['fee']}"
    if t.get("reason"):
        out += f"\n            {t['reason']}"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="multi_transfers", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="runs/multi/state.db")
    ap.add_argument("--all", action="store_true", help="every transfer, not the last 20")
    ap.add_argument("--resolve", default="", metavar="ID", help="the transfer to close (its id or first characters)")
    ap.add_argument("--as", dest="outcome", choices=(CREDITED, FAILED), help="what the lookup showed")
    ap.add_argument("--note", default="", help="how you know: where you looked and what it said")
    a = ap.parse_args(argv)
    if not Path(a.db).exists():
        print(f"no state file at {a.db}")
        return 1
    store = Store(a.db)
    try:
        everything = sorted(store.transfers(), key=lambda t: float(t.get("created_at") or 0))
        if a.resolve:
            if not a.outcome or not a.note.strip():
                print("  --resolve needs --as credited|failed and a --note saying how you know")
                return 1
            matches = [t for t in everything if t["id"].startswith(a.resolve.lower())]
            if len(matches) != 1:
                print(f"  {len(matches)} transfers match {a.resolve!r}: give more of the id")
                return 1
            transfer = matches[0]
            if transfer["status"] not in RESOLVABLE:
                print(f"  {transfer['id'][:8]} is {transfer['status']}: the trader follows it itself, nothing to close")
                return 1
            now = time.time()
            transfer["history"] = list(transfer.get("history") or []) + [
                {"t": round(now, 3), "from": transfer["status"], "to": a.outcome, "reason": f"by the owner: {a.note}"}]
            transfer.update(status=a.outcome, reason=f"closed by the owner: {a.note}", updated_at=now)
            if a.outcome == CREDITED:
                transfer["credited_at"] = now
            store.save_transfer(transfer)
            print(f"  closed {transfer['id'][:8]} as {a.outcome}.  Now clear the halt (runbook, 'Clearing a halt'): "
                  + (f"python -m scripts.live_status --live-dir runs/multi/live --resolve {transfer['tx_hash']} "
                     "--note \"...\", then " if transfer.get("tx_hash") and transfer["kind"] == "deposit" else "")
                  + "delete runs/multi/live/KILL")
            print(line(transfer))
            return 0
        open_ = [t for t in everything if t["status"] in OPEN]
        print(f"OPEN ({len(open_)})" + ("  -- an uncertain one halts the trader: look it up, then --resolve"
                                        if any(t["status"] == UNCERTAIN for t in open_) else ""))
        print("\n".join(line(t) for t in open_) or "  none")
        shown = everything if a.all else everything[-20:]
        print(f"\n{'ALL' if a.all else 'THE LAST 20'} ({len(shown)} of {len(everything)})")
        print("\n".join(line(t) for t in shown) or "  none")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
