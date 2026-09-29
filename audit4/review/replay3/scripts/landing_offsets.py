"""How late does replay3's "fresh" landing put the swap (and hence the IOC
hedge) after the decision, per chain? Uses replay3._landing exactly as the
replay does (latency 2 s, max wait 60 s) on every 6th row of a few routes.

    venv/Scripts/python.exe audit4/review/replay3/scripts/landing_offsets.py
"""

import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
import replay3 as R  # noqa: E402

FILES = [
    "b1/rows/CARDS_two_point_solana_raydium_HnhpJPJgBG_CARDS-USDT.jsonl",
    "b1/rows/htx_payaiusdt_solana.jsonl",
    "b1/rows/gate_CLOUD_USDT_solana.jsonl",
    "b1/rows/gate_XCX_USDT_bsc.jsonl",
    "b1/rows/kucoin_LINGO-USDT_base.jsonl",
    "b1/rows/mexc_OLASUSDT_ethereum.jsonl",
]

for rel in FILES:
    f = ROOT / "audit3" / "recordings" / rel
    data = R.load(f)
    for rid, rows in data.items():
        times = [r.t for r in rows]
        offs, skipped = [], 0
        for idx in range(0, len(rows) - 100, 6):
            now = rows[idx].t
            j = R._landing(rows, times, idx, now + 2.0, True, 60.0)
            if j is None:
                break
            if j < 0:
                skipped += 1
                continue
            offs.append(rows[j].t - now)
        offs.sort()
        q = lambda p: offs[min(len(offs) - 1, int(p * len(offs)))]  # noqa: E731
        print(f"{rid[:50]:50} decisions {len(offs):5}  landing - decision: median {statistics.median(offs):5.2f} s, "
              f"p90 {q(0.9):5.2f}, max {offs[-1]:6.2f}; skipped (> 60 s) {skipped}")
