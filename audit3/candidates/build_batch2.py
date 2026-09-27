"""Batch 2 specs: batch 1 without Solana routes, the Uniswap V4 routes, and
the halved-floor scan's new candidates (depth-audited).

    python audit3/candidates/build_batch2.py --out audit3/candidates/batch2.json \
        audit3/candidates/batch1.json audit3/candidates/specs_v4.json audit3/candidates/specs_halved_scan.json

Solana routes are left out on purpose (audit3/NOTES.md, 2026-09-27 ~16:45
UTC): their pool leg is tested by executable Jupiter quotes on the trigger
(audit3/replay/jupiter_triggered.py), which needs the keyless Jupiter budget
the recorder's price polling would use. Specs the depth audit dropped
(max_notional_usd == 0) are left out and counted.
"""

from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("specs", nargs="+")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    seen, out = set(), []
    dropped = collections.Counter()
    for path in args.specs:
        if not Path(path).exists():
            print("missing", path)
            continue
        for s in json.loads(Path(path).read_text(encoding="utf-8")):
            if s["chain"] == "solana":
                dropped["solana (triggered Jupiter test instead)"] += 1
                continue
            if s.get("max_notional_usd") == 0.0:
                dropped["depth audit: no size clears"] += 1
                continue
            key = (s["venue"], s["symbol"], s["chain"], s["pool"].lower(), s["strategy"])
            if key in seen:
                dropped["duplicate"] += 1
                continue
            seen.add(key)
            out.append(s)
    Path(args.out).write_text(json.dumps(out, indent=1), encoding="utf-8")
    by = collections.Counter((s["venue"], s.get("source")) for s in out)
    print(f"{len(out)} specs -> {args.out}; dropped {dict(dropped)}")
    for k, v in sorted(by.items()):
        print(f"  {k[0]:7} {str(k[1]):24} {v}")


if __name__ == "__main__":
    main()
