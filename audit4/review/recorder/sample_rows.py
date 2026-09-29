"""Sampled read of every route file of a recording (read-only, streaming by seek).

For each route file, K rows at evenly spaced byte offsets are parsed. Per route it reports
pool-vs-exchange-mid disagreement, book staleness at the row time, and file size.

    venv/Scripts/python.exe audit4/review/recorder/sample_rows.py audit3/recordings/b2 60 > out.csv
"""
from __future__ import annotations

import csv
import json
import os
import statistics as st
import sys
from pathlib import Path


def sample_file(path: Path, k: int) -> list[dict]:
    size = path.stat().st_size
    rows = []
    if size == 0:
        return rows
    with path.open("rb") as fh:
        for i in range(k):
            off = int(size * i / k)
            fh.seek(off)
            if off:
                fh.readline()  # partial line
            line = fh.readline()
            if not line.endswith(b"\n"):
                continue
            try:
                rows.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    return rows


def q(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]


def main(rec: str, k: int) -> None:
    rec = Path(rec)
    specs = {s["route_id"]: s for s in json.loads((rec / "specs.json").read_text())}
    safe = {"".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in rid)[:150]: rid for rid in specs}
    w = csv.writer(sys.stdout)
    w.writerow(["route", "venue", "chain", "strategy", "dex", "pool_kind_hint", "mb", "n",
                "med_abs_dev_bps", "med_dev_bps", "frac_dev_gt_5pct", "med_spread_bps",
                "got_age_p50", "got_age_p90", "got_age_max", "ts_age_p50", "ts_age_p90",
                "frac_got_gt2", "frac_got_gt5", "frac_got_gt30", "frac_ts_zero",
                "bridge_dev_med_bps", "row_span_h"])
    for f in sorted((rec / "rows").iterdir()):
        rid = safe.get(f.stem)
        s = specs.get(rid, {})
        rows = sample_file(f, k)
        devs, sdevs, spreads, ga, ta, tz, bdev = [], [], [], [], [], 0, []
        for r in rows:
            mid = 0.5 * (r["bid"] + r["ask"])
            if mid > 0 and r["reference"] > 0:
                d = (r["reference"] / mid - 1) * 1e4
                devs.append(abs(d))
                sdevs.append(d)
                spreads.append((r["ask"] - r["bid"]) / mid * 1e4)
            ga.append(r["t"] - r["book_got_at"])
            if r.get("book_ts"):
                ta.append(r["t"] - r["book_ts"] / 1000.0)
            else:
                tz += 1
            if r.get("bridge_bids") and r.get("bridge_asks"):
                bm = 0.5 * (r["bridge_bids"][0][0] + r["bridge_asks"][0][0])
                bdev.append((r["bridge"] / bm - 1) * 1e4)
        n = len(rows)
        span = (rows[-1]["t"] - rows[0]["t"]) / 3600 if n > 1 else 0
        w.writerow([rid or f.stem, s.get("venue"), s.get("chain"), s.get("strategy"), s.get("dex"),
                    "v4" if len(s.get("pool", "")) == 66 else "", round(f.stat().st_size / 1e6, 1), n,
                    round(st.median(devs), 1) if devs else "", round(st.median(sdevs), 1) if sdevs else "",
                    round(sum(1 for d in devs if d > 500) / len(devs), 3) if devs else "",
                    round(st.median(spreads), 1) if spreads else "",
                    round(q(ga, .5), 2) if ga else "", round(q(ga, .9), 2) if ga else "",
                    round(max(ga), 1) if ga else "",
                    round(q(ta, .5), 2) if ta else "", round(q(ta, .9), 2) if ta else "",
                    round(sum(1 for a in ga if a > 2) / n, 3) if n else "",
                    round(sum(1 for a in ga if a > 5) / n, 3) if n else "",
                    round(sum(1 for a in ga if a > 30) / n, 3) if n else "",
                    round(tz / n, 3) if n else "",
                    round(st.median(bdev), 2) if bdev else "", round(span, 2)])
        sys.stdout.flush()


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 60)
