"""Was an old POP book in out/blocks_final.jsonl a stalled feed or an
unchanged book?

One websocket carries every symbol.  If the feed had stalled, every
symbol's ``book_age_ms`` would be large at the same block.  If only POP's
is large while AKE's (an active market on the same chain, so the same
block and the same ``seen_at``) is fresh, the feed was alive and POP's
book had simply not changed -- KuCoin pushes level2Depth50 on change.

Streams the file; writes nothing under out/.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "out" / "blocks_final.jsonl"


def main() -> int:
    ages_by_block: dict[int, dict[str, float]] = defaultdict(dict)
    cond_by_block: dict[int, set] = defaultdict(set)
    with PATH.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("chain") != "bsc":
                continue
            block = int(row["block"])
            ages_by_block[block][row["token"]] = float(row.get("book_age_ms", 0))
            if row.get("side"):
                cond_by_block[block].add(row["token"])
    stalled = alive = unknown = 0
    stalled_cond = alive_cond = 0
    worst_alive = 0.0
    for block, ages in ages_by_block.items():
        pop = ages.get("POP")
        if pop is None or pop <= 1_000:
            continue
        others = [ages[t] for t in ("AKE", "MUBARAK", "HANA", "UB", "AIOZ", "TOKEN") if t in ages]
        if not others:
            unknown += 1
            continue
        if min(others) <= 500:
            alive += 1
            worst_alive = max(worst_alive, pop)
            if "POP" in cond_by_block[block]:
                alive_cond += 1
        else:
            stalled += 1
            if "POP" in cond_by_block[block]:
                stalled_cond += 1
    print("BSC blocks where POP's book was older than 1 s:")
    print(f"  feed alive (some other symbol's book under 0.5 s old at the same block): {alive:,} "
          f"(of which POP condition met: {alive_cond:,}); oldest POP book while alive {worst_alive/1000:.1f} s")
    print(f"  every symbol's book old at the same block (a stall):                    {stalled:,} "
          f"(of which POP condition met: {stalled_cond:,})")
    print(f"  no other symbol at that block:                                           {unknown:,}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
