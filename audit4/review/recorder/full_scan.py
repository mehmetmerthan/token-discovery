"""Full streaming scan of selected route files: row timing, block sequence, book age runs.

    venv/Scripts/python.exe audit4/review/recorder/full_scan.py audit3/recordings/b2 <route-file-stem> ...

Only a few fields are pulled from each line with regular expressions; a line is never fully parsed.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

RE_T = re.compile(rb'^\{"t": ([0-9.]+)')
RE_BLOCK = re.compile(rb'"block": (\d+|null)')
RE_GOT = re.compile(rb'"book_got_at": ([0-9.]+)')
RE_TS = re.compile(rb'"book_ts": (\d+)')
RE_REF = re.compile(rb'"reference": ([0-9.eE+-]+)')


def q(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))]


def scan(path: Path) -> dict:
    ts, blocks, gots, bts, refs = [], [], [], [], []
    partial = 0
    with path.open("rb") as fh:
        for line in fh:
            if not line.endswith(b"\n"):
                partial += 1
                continue
            m = RE_T.match(line)
            if not m:
                partial += 1
                continue
            ts.append(float(m.group(1)))
            b = RE_BLOCK.search(line)
            blocks.append(int(b.group(1)) if b and b.group(1) != b"null" else None)
            g = RE_GOT.search(line)
            gots.append(float(g.group(1)) if g else None)
            k = RE_TS.search(line)
            bts.append(int(k.group(1)) if k else 0)
            r = RE_REF.search(line)
            refs.append(float(r.group(1)) if r else None)
    n = len(ts)
    if n < 2:
        return {"file": path.name, "rows": n}
    span = ts[-1] - ts[0]
    secs = {int(t) for t in ts}
    dups = n - len(secs)
    gaps = [(ts[i - 1], ts[i] - ts[i - 1]) for i in range(1, n) if ts[i] - ts[i - 1] > 1.5]
    frac = [t - int(t) for t in ts]
    # block sequence
    same = back = nulls = 0
    back_ex = []
    for i in range(1, n):
        if blocks[i] is None:
            nulls += 1
            continue
        if blocks[i - 1] is None:
            continue
        if blocks[i] == blocks[i - 1]:
            same += 1
        elif blocks[i] < blocks[i - 1]:
            back += 1
            if len(back_ex) < 5:
                back_ex.append((round(ts[i], 1), blocks[i - 1], blocks[i]))
    # same block but different reference = impossible unless the RPC answered from another node
    same_block_diff_ref = sum(1 for i in range(1, n) if blocks[i] is not None and blocks[i] == blocks[i - 1]
                              and refs[i] is not None and refs[i - 1] is not None and refs[i] != refs[i - 1]
                              and False)
    # book age runs: longest stretch with an unchanged book_got_at
    ages = [ts[i] - gots[i] for i in range(n) if gots[i] is not None]
    longest, start, cur_start = 0.0, None, 0
    for i in range(1, n + 1):
        if i == n or gots[i] != gots[cur_start]:
            dur = ts[i - 1] - ts[cur_start]
            if dur > longest:
                longest, start = dur, ts[cur_start]
            cur_start = i
    # gas-refresh periodicity: gaps whose start is ~600 s apart
    gap_times = [round(g[0]) for g in gaps]
    return {
        "file": path.name, "rows": n, "partial_lines": partial, "span_h": round(span / 3600, 2),
        "row_coverage": round(len(secs) / (span + 1), 4), "dup_second_rows": dups,
        "gaps_gt1.5s": len(gaps), "gap_p50_s": round(q([g[1] for g in gaps], .5) or 0, 2),
        "gap_max_s": round(max([g[1] for g in gaps], default=0), 1),
        "gaps_ge3s": sum(1 for g in gaps if g[1] >= 3), "gaps_ge10s": sum(1 for g in gaps if g[1] >= 10),
        "t_frac_p50": round(q(frac, .5), 3), "t_frac_p90": round(q(frac, .9), 3), "t_frac_p99": round(q(frac, .99), 3),
        "block_null": nulls, "block_same_as_prev": round(same / max(1, n - 1), 3), "block_backwards": back,
        "block_back_examples": back_ex,
        "book_age_p50": round(q(ages, .5), 2), "book_age_p90": round(q(ages, .9), 2),
        "book_age_p99": round(q(ages, .99), 2),
        "frac_age_gt2": round(sum(1 for a in ages if a > 2) / len(ages), 4),
        "frac_age_gt5": round(sum(1 for a in ages if a > 5) / len(ages), 4),
        "frac_age_gt30": round(sum(1 for a in ages if a > 30) / len(ages), 4),
        "longest_unchanged_book_s": round(longest, 1), "longest_at": start,
        "first_gap_starts": gap_times[:12],
    }


if __name__ == "__main__":
    rec = Path(sys.argv[1])
    for stem in sys.argv[2:]:
        print(json.dumps(scan(rec / "rows" / (stem if stem.endswith(".jsonl") else stem + ".jsonl"))))
        sys.stdout.flush()
