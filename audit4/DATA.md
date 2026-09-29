# The recordings after the clean-up of 2026-09-29

The owner asked to shrink the project before the live test, and chose
"compress, delete temp": every raw recording is kept, compressed without
loss, and only temporary or superseded files are deleted. Compression
freed about 129 GB; the project now takes 8.0 GB on disk (the `venv`
included).

## Compressed (nothing lost)

`audit4/week/compress_paths.py` gzipped every `.jsonl` under the paths
below at level 6. For each file it read the `.gz` back and compared the
line count, the byte count and the last line with the original before it
deleted the original. 3,242 files, 134.87 GB to 5.80 GB (23x), 0 failures,
256 s. There is one line per file in `audit4/data/compressed_manifest.jsonl`
(path, bytes, lines, gz_bytes, status), and progress in
`audit4/data/compress_2026-09-29.log`.

| path | files | lines | before | after |
|---|---:|---:|---:|---:|
| `audit3/recordings/b1` | 1,116 | 44,568,593 | 57.86 GB | 2.05 GB |
| `audit3/recordings/b2` | 1,058 | 40,763,905 | 51.79 GB | 2.47 GB |
| `audit3/recordings/b2b` | 1,058 | 16,554,623 | 22.28 GB | 0.92 GB |
| `audit3/venues_full.jsonl` | 1 | 185,332 | 0.51 GB | 0.08 GB |
| `out/venues_day1.jsonl` | 1 | 217,220 | 0.48 GB | 0.07 GB |
| `audit2/review/scanner/rows.jsonl` | 1 | 215,833 | 0.39 GB | 0.05 GB |
| `audit3/venues_halved.jsonl` | 1 | 145,040 | 0.38 GB | 0.06 GB |
| `audit4/scan_fresh.jsonl` | 1 | 103,695 | 0.27 GB | 0.04 GB |
| `out/taker_reality_final.jsonl` | 1 | 213,830 | 0.23 GB | 0.01 GB |
| `audit3/engine_full/audit_ticks.jsonl` | 1 | 14,905 | 0.20 GB | 0.01 GB |
| `audit2/recordings/taker_1s_day.jsonl` | 1 | 181,386 | 0.19 GB | 0.01 GB |
| `out/blocks_final.jsonl` | 1 | 419,211 | 0.18 GB | 0.01 GB |
| `audit2/venues_fresh.jsonl` | 1 | 48,265 | 0.11 GB | 0.02 GB |

Each file now sits beside its old name with `.gz` added.

- **Read directly:** `audit4/replay4` reads both `.jsonl` and `.jsonl.gz`,
  so this audit's replays run unchanged.
- **Restore first:** audit3's replay (`audit3/replay/`) and the project's
  `scripts/analyse_*` read plain `.jsonl`, so restore a file before
  running them on it. The commands in `CLAUDE.md` for
  `out/taker_reality_final.jsonl`, `out/blocks_final.jsonl` and
  `out/venues_day1.jsonl` need that step. Restore with
  `gunzip -k out/blocks_final.jsonl.gz`, or from Python:
  ```
  python -c "import gzip,shutil,sys; shutil.copyfileobj(gzip.open(sys.argv[1],'rb'), open(sys.argv[1][:-3],'wb'))" out/blocks_final.jsonl.gz
  ```

Left as they were, about 300 MB in all, which was not worth changing a
path the documents cite for:
- `out/taker_reality_1.jsonl` (55 MB) and `out/taker_reality_pop_day2.jsonl` (43 MB);
- `audit2/recordings/taker_1s_pop.jsonl` (32 MB);
- `audit2/review/scanner/universes.jsonl` (66 MB);
- `audit2/replay/cache/today_partial_day.jsonl` (101 MB);
- `audit4/recordings/`, which is already written compressed (1.2 GB).

## Deleted

| what | why |
|---|---|
| `audit4/tmp/` | scratch output of this audit's runs |
| `audit4/results/b1_full_v3.json` and `.closability.json`, `b1_full_v3.log` | superseded by `b1_full_v4` (sizing made margin-aware) |
| `audit4/results/b2_full_v1.log`, `b2_full_v2.log`, `b2_full_v3.json` and `.closability.json`, `b2_full_v3.log`, `b2_v3_realism.json`/`.md`, `b2_v3_summary.md` | superseded by `b2_full_v4` and its realism files |
| `audit4/results/persistence_sun_mon.json`/`.md` | superseded by `persistence_sun_mon_v4` and `persistence_3days` |
| `out/venues_smoke*.jsonl`, `.log`, `_analysis.json` (three smoke runs and an old-code run) | smoke tests of the venue scanner, never cited |

The deleted result files that were in git stay in the branch's history
(commit `19f2134` and earlier). Nothing under `runs/` was touched, and no
evidence that `CLAUDE.md` or an audit document cites was deleted.

## From here on

The live path writes its own record: one journal per run in
`runs/live/journal/`, read by `python -m scripts.live_report` (branch
`live-ready`, commit `5b6e98e`; `docs/live-runbook.md`, "The journal").
