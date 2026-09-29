"""Compress recorded data in place, losslessly (the owner's clean-up of 2026-09-29).

    venv/Scripts/python.exe audit4/week/compress_paths.py PATH [PATH ...] --manifest audit4/data/compressed_manifest.jsonl

Every ``*.jsonl`` file under the given directories (and every given file) becomes
``<name>.jsonl.gz`` (gzip level 6).  The plain file is removed only after the
compressed copy has been read back in full and matches its line count, its byte
count and its last line; a mismatch keeps the original and is reported.  One line
per file goes to the manifest: path, bytes, lines, compressed bytes, status.
``gunzip`` restores any file exactly.

Only paths inside this repository are accepted, and only ``.jsonl`` files are
touched; nothing is deleted except an original whose compressed copy verified.
"""

from __future__ import annotations

import argparse
import gzip
import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def one(path_str: str) -> dict:
    p = Path(path_str)
    gz = Path(path_str + ".gz")
    record = {"path": str(p.relative_to(ROOT)), "bytes": 0, "lines": 0, "gz_bytes": 0, "status": ""}
    try:
        size = p.stat().st_size
        n = 0
        last = b""
        with open(p, "rb") as src, gzip.open(gz, "wb", compresslevel=6) as dst:
            for line in src:
                dst.write(line)
                n += 1
                last = line
        m = 0
        count = 0
        last2 = b""
        with gzip.open(gz, "rb") as chk:
            for line in chk:
                m += 1
                count += len(line)
                last2 = line
        record.update(bytes=size, lines=n, gz_bytes=gz.stat().st_size)
        if m != n or count != size or last2 != last:
            gz.unlink(missing_ok=True)
            record["status"] = f"MISMATCH lines {n}/{m} bytes {size}/{count}; original kept"
            return record
        os.remove(p)
        record["status"] = "ok"
        return record
    except Exception as exc:  # noqa: BLE001
        if gz.exists() and p.exists():
            gz.unlink(missing_ok=True)
        record["status"] = f"ERROR {exc!r}; original kept"
        return record


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    files: list[str] = []
    for raw in a.paths:
        path = Path(raw).resolve()
        if ROOT not in path.parents and path != ROOT:
            sys.exit(f"refusing: {path} is outside the repository")
        if path.is_file() and path.suffix == ".jsonl":
            files.append(str(path))
        elif path.is_dir():
            files.extend(str(f) for f in sorted(path.rglob("*.jsonl")))
    files = sorted(set(files), key=lambda f: -Path(f).stat().st_size)
    total = sum(Path(f).stat().st_size for f in files)
    print(f"{len(files)} files, {total / 1e9:,.2f} GB to compress", flush=True)
    t0 = time.time()
    done_bytes = 0
    bad = 0
    Path(a.manifest).parent.mkdir(parents=True, exist_ok=True)
    with mp.Pool(a.workers) as pool, open(a.manifest, "a", encoding="utf-8") as man:
        for k, rec in enumerate(pool.imap_unordered(one, files, chunksize=2)):
            man.write(json.dumps(rec) + "\n")
            man.flush()
            done_bytes += rec["bytes"]
            if rec["status"] != "ok":
                bad += 1
                print(rec, flush=True)
            if (k + 1) % 200 == 0:
                print(f"{k + 1}/{len(files)} files, {done_bytes / 1e9:,.1f} GB, {time.time() - t0:,.0f} s", flush=True)
    print(f"done: {len(files)} files, {bad} not compressed, {time.time() - t0:,.0f} s", flush=True)


if __name__ == "__main__":
    main()
