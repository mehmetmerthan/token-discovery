"""After a logged websocket drop, how long do a venue's rows keep carrying a book received BEFORE the drop?

    venv/Scripts/python.exe audit4/review/recorder/reconnect_stale.py audit3/recordings/b2b gate 2026-09-28T18:15:32

For every route of the venue: the first row after drop + 3 s; if its book_got_at is earlier than the drop,
the book is a pre-disconnect book the feed never refreshed; its lifetime = time until book_got_at moves past
the drop. Read-only, regex streaming.
"""
from __future__ import annotations

import calendar
import json
import re
import statistics
import sys
import time
from pathlib import Path

RT = re.compile(rb'^\{"t": ([0-9.]+)')
RG = re.compile(rb'"book_got_at": ([0-9.]+)')


def main(rec, venue, when):
    drop = calendar.timegm(time.strptime(when, "%Y-%m-%dT%H:%M:%S"))
    specs = json.loads((Path(rec) / "specs.json").read_text())
    safe = lambda rid: "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in rid)[:150]  # noqa: E731
    lives, n, stale = [], 0, 0
    for s in specs:
        if s["venue"] != venue:
            continue
        p = Path(rec) / "rows" / (safe(s["route_id"]) + ".jsonl")
        n += 1
        state, start = 0, None
        with p.open("rb") as fh:
            for line in fh:
                m = RT.match(line)
                if not m:
                    continue
                t = float(m.group(1))
                if t < drop + 3:
                    continue
                g = float(RG.search(line).group(1))
                if state == 0:
                    if g >= drop:
                        break  # refreshed already
                    state, start = 1, t
                    stale += 1
                elif g >= drop:
                    lives.append(t - drop)
                    break
            else:
                if state == 1:
                    lives.append(float("inf"))
    fin = [x for x in lives if x != float("inf")]
    print(f"{venue} drop {when} UTC: {n} routes, {stale} still on a pre-drop book 3 s after it; "
          f"lifetime median {statistics.median(fin) if fin else None:.0f} s, max {max(fin) if fin else None:.0f} s, "
          f"never refreshed before the end: {sum(1 for x in lives if x == float('inf'))}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
