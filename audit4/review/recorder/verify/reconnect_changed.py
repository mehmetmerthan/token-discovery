"""R4 check: after a logged drop, were the pre-drop books that stayed in rows actually wrong?

For each route of the venue whose row at drop+3 s still carries a pre-drop book: compare that book's
top 5 levels a side with the first refreshed book (book_got_at >= drop). Equal = the book was quiet and
the pre-drop copy was still right; different = the rows carried a stale book for that long.
    venv/Scripts/python.exe audit4/review/recorder/verify/reconnect_changed.py audit3/recordings/b2b gate 2026-09-28T18:15:32
"""
from __future__ import annotations

import calendar
import json
import re
import sys
import time
from pathlib import Path

RT = re.compile(rb'^\{"t": ([0-9.]+)')
RG = re.compile(rb'"book_got_at": ([0-9.]+)')


def main(rec: str, venue: str, when: str) -> None:
    drop = calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%S"))
    specs = json.loads((Path(rec) / "specs.json").read_text())
    safe = lambda rid: "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in rid)[:150]  # noqa: E731
    same = diff = top_same = 0
    seen_sym = set()
    details = []
    for s in specs:
        if s["venue"] != venue or s["symbol"] in seen_sym:
            continue
        seen_sym.add(s["symbol"])
        p = Path(rec) / "rows" / (safe(s["route_id"]) + ".jsonl")
        if not p.exists() or p.stat().st_size == 0:
            continue
        old = None
        with p.open("rb") as fh:
            for line in fh:
                m = RT.match(line)
                if not m:
                    continue
                t = float(m.group(1))
                if t < drop + 3:
                    continue
                g = float(RG.search(line).group(1))
                if old is None:
                    if g >= drop:
                        break
                    old = json.loads(line)
                    continue
                if g >= drop:
                    new = json.loads(line)
                    a = (old["bids"][:5], old["asks"][:5])
                    b = (new["bids"][:5], new["asks"][:5])
                    ok = a == b
                    same += ok
                    diff += not ok
                    top_same += (old["bids"][0] == new["bids"][0] and old["asks"][0] == new["asks"][0])
                    details.append({"symbol": s["symbol"], "stale_s": round(t - drop, 1), "top5_equal": ok,
                                    "top_equal": old["bids"][0] == new["bids"][0] and old["asks"][0] == new["asks"][0]})
                    break
    print(json.dumps({"venue": venue, "drop": when, "symbols_stale": same + diff, "top5_equal_after_refresh": same,
                      "top5_changed": diff, "best_bid_ask_equal": top_same, "details": details}, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
