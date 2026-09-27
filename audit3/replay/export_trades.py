"""Write per-route trade logs from a run_batch results file as JSONL files.

    python audit3/replay/export_trades.py audit3/replay/results/b1.json --routes id1,id2 \
        [--log trade_log_live] [--dir audit3/replay/trades]

For book_behind.py and onchain_swaps.py, which read one trade log per route.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_replay import safe_name  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("--routes", required=True)
    ap.add_argument("--log", default="trade_log_live")
    ap.add_argument("--dir", default="audit3/replay/trades")
    args = ap.parse_args()
    data = json.loads(Path(args.results).read_text())
    routes = data["routes"] if "routes" in data else data
    out = Path(args.dir)
    out.mkdir(parents=True, exist_ok=True)
    for rid in args.routes.split(","):
        r = routes.get(rid)
        if not r or args.log not in r:
            print("no trade log for", rid)
            continue
        path = out / f"{Path(args.results).stem}_{safe_name(rid)}_{args.log}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for t in r[args.log]:
                fh.write(json.dumps(t) + "\n")
        print(len(r[args.log]), "->", path)


if __name__ == "__main__":
    main()
