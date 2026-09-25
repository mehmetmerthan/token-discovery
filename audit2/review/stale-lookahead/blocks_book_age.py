"""How old the KuCoin book was in out/blocks_final.jsonl when the taker
condition was judged met, per token.

``book_age_ms`` = block seen (local clock) minus the websocket snapshot's
local arrival time; ``book_ts`` is the exchange's own millisecond stamp.
``scripts/analyse_blocks.py`` accepts rows up to ``max_book_age_ms`` =
30,000 ms by default.  A book that stopped updating while the pool kept
moving shows a gap that is an artefact of the stall, so this counts how
much of the condition-met population sits on a book older than a block.

Streams the file; writes nothing under out/.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "out" / "blocks_final.jsonl"
BOUNDS = (500, 1_000, 2_000, 5_000, 10_000, 30_000)


def main() -> int:
    rows = 0
    cond = defaultdict(int)
    cond_age = defaultdict(list)
    all_age = defaultdict(list)
    exch_lag = defaultdict(list)
    max_seen = defaultdict(float)
    with PATH.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            rows += 1
            tok = row.get("token", "?")
            age = float(row.get("book_age_ms", 0))
            all_age[tok].append(age)
            max_seen[tok] = max(max_seen[tok], age)
            ts = row.get("book_ts") or 0
            if ts:
                exch_lag[tok].append(row["t"] * 1000.0 - float(ts) - age)
            if row.get("side"):
                cond[tok] += 1
                cond_age[tok].append(age)
    print(f"rows: {rows:,}")
    print("\ncondition-met rows by book age (block seen minus snapshot arrival):")
    print(f"{'token':8} {'cond':>6} " + " ".join(f">{b/1000:g}s".rjust(7) for b in BOUNDS) + "   max_age_s")
    for tok in sorted(cond):
        ages = cond_age[tok]
        cells = " ".join(f"{sum(1 for a in ages if a > b):7d}" for b in BOUNDS)
        print(f"{tok:8} {cond[tok]:6d} {cells}   {max_seen[tok]/1000:.1f}")
    print("\nall rows: share with book older than 1 s / 5 s, and exchange-stamp lag")
    print("(local arrival minus exchange stamp; includes clock offset, so the spread matters, not the level)")
    for tok in sorted(all_age):
        ages = all_age[tok]
        n = len(ages)
        lag = sorted(exch_lag[tok])
        if lag:
            med = lag[len(lag) // 2]
            p99 = lag[min(len(lag) - 1, int(0.99 * (len(lag) - 1)))]
        else:
            med = p99 = float("nan")
        print(
            f"{tok:8} rows {n:8,}  >1s {100*sum(1 for a in ages if a > 1000)/n:5.2f}%  "
            f">5s {100*sum(1 for a in ages if a > 5000)/n:5.2f}%  "
            f"exchange-stamp lag median {med:7.0f} ms  p99 {p99:7.0f} ms"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
