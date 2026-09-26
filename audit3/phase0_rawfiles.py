"""Phase 0: inventory of every raw evidence file (read-only).

For each file: lines, parse errors, record types, first/last timestamp (UTC),
window length, gaps between consecutive distinct timestamps above a
threshold, and the routes/tokens it holds with their row counts. Streams the
files line by line; nothing is written next to them.

    python audit3/phase0_rawfiles.py > audit3/phase0_rawfiles.txt
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FILES = [
    ("out/taker_reality_1.jsonl", "taker", 5.0),
    ("out/taker_reality_final.jsonl", "taker", 5.0),
    ("out/blocks_final.jsonl", "blocks", 10.0),
    ("out/taker_reality_pop_day2.jsonl", "taker", 5.0),
    ("audit2/recordings/taker_1s_day.jsonl", "taker", 5.0),
    ("audit2/recordings/taker_1s_pop.jsonl", "taker", 5.0),
    ("out/venues_day1.jsonl", "venues", 180.0),
    ("audit2/venues_fresh.jsonl", "venues", 180.0),
]


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def scan(path: Path, kind: str, gap_s: float) -> dict:
    lines = bad = 0
    types: Counter = Counter()
    routes: Counter = Counter()
    first = last = None
    prev_t = None
    gaps: list[tuple[float, float]] = []
    distinct_t = 0
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            lines += 1
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                bad += 1
                continue
            if kind == "venues":
                types[row.get("type", "?")] += 1
                t = row.get("ts")
                if row.get("type") == "route" or "route_id" in row:
                    routes[row.get("route_id") or row.get("route", "?")] += 1
            else:
                types["row"] += 1
                t = row.get("t")
                routes[row.get("route", "?")] += 1
            if not isinstance(t, (int, float)):
                continue
            if first is None or t < first:
                first = t
            if last is None or t > last:
                last = t
            if prev_t is None or t != prev_t:
                if prev_t is not None and t - prev_t > gap_s:
                    gaps.append((prev_t, t - prev_t))
                if prev_t is None or t > prev_t:
                    distinct_t += 1
                prev_t = t
    return {
        "lines": lines,
        "bad": bad,
        "types": dict(types),
        "first": first,
        "last": last,
        "hours": (last - first) / 3600.0 if first and last else 0.0,
        "distinct_t": distinct_t,
        "gaps": gaps,
        "routes": routes,
    }


def main() -> None:
    for rel, kind, gap_s in FILES:
        path = ROOT / rel
        print(f"=== {rel}")
        if not path.exists():
            print("   MISSING")
            continue
        info = scan(path, kind, gap_s)
        print(
            f"   {path.stat().st_size / 1e6:,.1f} MB, {info['lines']:,} lines, "
            f"{info['bad']} unparseable, types {info['types']}"
        )
        if info["first"]:
            print(
                f"   window {utc(info['first'])} -> {utc(info['last'])} UTC, "
                f"{info['hours']:.2f} h, {info['distinct_t']:,} distinct timestamps"
            )
        big = sorted(info["gaps"], key=lambda g: -g[1])
        total_gap = sum(g[1] for g in info["gaps"])
        print(
            f"   gaps > {gap_s:.0f} s: {len(info['gaps'])} totalling {total_gap / 60:.1f} min;"
            + "".join(f" {utc(s)}+{d:.0f}s" for s, d in big[:5])
        )
        if kind != "venues":
            for route, n in info["routes"].most_common():
                print(f"     {n:>9,}  {route}")
        else:
            print(f"   distinct route ids in route rows: {len(info['routes']):,}")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
