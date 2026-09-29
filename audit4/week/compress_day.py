"""Compress one finished recording in place: every rows/*.jsonl and events/*.jsonl
becomes .jsonl.gz (gzip level 6); the plain file is removed only after the
compressed copy has been read back and matches its line count and last line.

    venv/Scripts/python.exe audit4/week/compress_day.py audit4/recordings/day1 [--workers 6]

Refuses to run on anything outside audit4/recordings.
"""

from __future__ import annotations

import argparse
import gzip
import multiprocessing as mp
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def one(path_str: str) -> tuple[str, str]:
    p = Path(path_str)
    gz = Path(path_str + ".gz")
    try:
        n = 0
        last = b""
        with open(p, "rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
            for line in src:
                dst.write(line)
                n += 1
                last = line
        m = 0
        last2 = b""
        with gzip.open(gz, "rb") as chk:
            for line in chk:
                m += 1
                last2 = line
        if m != n or last2 != last:
            gz.unlink(missing_ok=True)
            return path_str, f"MISMATCH {n} vs {m}"
        os.remove(p)
        return path_str, "ok"
    except Exception as exc:  # noqa: BLE001
        return path_str, f"ERROR {exc!r}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    rec = Path(a.recording).resolve()
    if (ROOT / "audit4" / "recordings") not in rec.parents:
        sys.exit(f"refusing: {rec} is not under audit4/recordings")
    files = [str(f) for sub in ("rows", "events") for f in (rec / sub).glob("*.jsonl")]
    bad = 0
    with mp.Pool(a.workers) as pool:
        for path, status in pool.imap_unordered(one, files, chunksize=4):
            if status != "ok":
                bad += 1
                print(path, status, flush=True)
    print(f"{len(files)} files, {bad} not compressed", flush=True)


if __name__ == "__main__":
    main()
