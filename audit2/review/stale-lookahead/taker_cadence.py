"""The 1-second recorder's real cadence, and what that says about skew
inside one sample.

``measure_taker_reality`` gathers the tickers, every book and every chain
read, then stamps the row with ``t`` taken *after* the gather.  The row
stores no per-leg time: not the book's own ``time`` from KuCoin, not the
chain read's ``observed_at``.  The loop sleeps ``max(0, 1 - elapsed)``, so
the gap between consecutive rows of a route equals the gather time
whenever that exceeded one second.  ``dt - 1`` is therefore a lower bound
on how far apart the legs of that sample could have been fetched.

Streams the files; writes nothing under out/.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FILES = (
    ROOT / "out" / "taker_reality_final.jsonl",
    ROOT / "out" / "taker_reality_pop_day2.jsonl",
)
BOUNDS = (2.0, 3.0, 6.0, 12.0, 30.0)


def scan(path: Path) -> None:
    last_t: dict[str, float] = {}
    rows = defaultdict(int)
    cond = defaultdict(int)
    dts = defaultdict(list)
    cond_dts = defaultdict(list)
    seq_same_cond = defaultdict(int)
    last_seq: dict[str, int] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            tok = row["token"]
            t = float(row["t"])
            rows[tok] += 1
            prev = last_t.get(tok)
            if prev is not None:
                dt = t - prev
                dts[tok].append(dt)
                if row.get("side"):
                    cond_dts[tok].append(dt)
                    if last_seq.get(tok) == row.get("sequence"):
                        seq_same_cond[tok] += 1
            if row.get("side"):
                cond[tok] += 1
            last_t[tok] = t
            last_seq[tok] = row.get("sequence")
    print(f"\n{path.name}")
    print(f"{'token':8} {'rows':>8} {'median dt':>10} " + " ".join(f">{b:g}s".rjust(6) for b in BOUNDS) + "  | cond rows, of which gather >2s / >6s, seq unchanged from prev row")
    for tok in sorted(rows):
        d = sorted(dts[tok])
        med = d[len(d) // 2] if d else float("nan")
        cells = " ".join(f"{sum(1 for x in d if x > b):6d}" for b in BOUNDS)
        cd = cond_dts[tok]
        print(
            f"{tok:8} {rows[tok]:8,} {med:10.3f} {cells}  | {cond[tok]:6d}  "
            f"{sum(1 for x in cd if x > 2.0):5d} / {sum(1 for x in cd if x > 6.0):4d}   {seq_same_cond[tok]:5d}"
        )


def main() -> int:
    for path in FILES:
        if path.exists():
            scan(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
