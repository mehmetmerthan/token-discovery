"""Parse the POP rows of a 1-second taker_reality recording into a compact pickle.

Reads the raw file once (read only) and keeps, per POP row: t, sequence, reference,
spread_bps, breakeven_bps, side, best bid/ask, crossing_usd, fill_usd, consumed,
and the top-10 asks/bids as (price, size) tuples.

    venv\\Scripts\\python.exe audit2/study_popbook/build_cache.py out/taker_reality_pop_day2.jsonl audit2/study_popbook/cache_pop_day2.pkl
"""
from __future__ import annotations

import json
import pickle
import sys
import time


def main(src: str, dst: str, token: str = "POP") -> int:
    needle = f'"token": "{token}"'
    rows = []
    started = time.time()
    total = kept = 0
    with open(src, "r", encoding="utf-8") as handle:
        for line in handle:
            total += 1
            if needle not in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("token") != token:
                continue
            kept += 1
            rows.append(
                {
                    "t": float(row["t"]),
                    "seq": int(row.get("sequence") or 0),
                    "ref": float(row["reference"]),
                    "spread": float(row["spread_bps"]),
                    "breakeven": float(row["breakeven_bps"]),
                    "side": row.get("side") or "",
                    "bid": float(row["bid"]),
                    "ask": float(row["ask"]),
                    "crossing": float(row.get("crossing_usd") or 0.0),
                    "fill": float(row.get("fill_usd") or 0.0),
                    "consumed": [tuple(x) for x in (row.get("consumed") or [])],
                    "asks": [(float(p), float(s)) for p, s in row.get("asks") or []],
                    "bids": [(float(p), float(s)) for p, s in row.get("bids") or []],
                    "cex_fee": float(row.get("cex_taker_fee_bps") or 0.0),
                    "dex_fee": float(row.get("dex_fee_bps") or 0.0),
                    "dex_slip": float(row.get("dex_slip_bps") or 0.0),
                    "gas": float(row.get("gas_usd") or 0.0),
                    "max_notional": float(row.get("max_notional_usd") or 0.0),
                    "route": row.get("route", ""),
                }
            )
            if kept % 10000 == 0:
                print(f"{kept} kept of {total} lines, {time.time() - started:.0f} s", flush=True)
    rows.sort(key=lambda r: r["t"])
    with open(dst, "wb") as handle:
        pickle.dump({"source": src, "token": token, "rows": rows}, handle, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"done: {kept} POP rows of {total} lines -> {dst} in {time.time() - started:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "POP"))
