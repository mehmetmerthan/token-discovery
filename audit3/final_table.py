"""Section 4 of the report: one row per route from the replay results.

    python audit3/final_table.py audit3/replay/results/b1.json [b2.json ...] \
        --turnover --hedge --out audit3/final_table.md

For each route and recording: window (UTC), hours, the engine-rule cell
(decided, delivered, trades, wins, still there 6 s later, gate), the arrival
fill (the exchange leg filled on the book as it stands when the order
arrives), strict fill, the 1-second cadence, inventory-bounded net at $500,
$1,000 and $2,000 per bucket with transfers, the token half's mark-to-market
range at $1,000 per bucket, and optionally the share of KuCoin's actual
turnover the trades would take and whether a perpetual exists anywhere.
Routes with no trade in any cell are summarised in one line each.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "phase3"))


def utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%m-%d %H:%M")


def usd(x):
    if x is None:
        return "n/a"
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+")
    ap.add_argument("--turnover", action="store_true")
    ap.add_argument("--hedge", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    rows, quiet = [], []
    for path in args.results:
        d = json.load(open(path))
        for rid, r in d["routes"].items():
            c = r["cells"]
            e = c.get("engine", {})
            any_trade = any(v.get("trades", 0) for v in c.values())
            if not any_trade:
                quiet.append((rid, r, path))
                continue
            rows.append((rid, r, path))
    turnover = {}
    if args.turnover:
        from turnover import kucoin_turnover
        for rid, r, path in rows:
            sym = rid.split("|")[-1].split("+")[0] if "|" in rid else rid.split(":")[1]
            if "|" in rid or rid.startswith("kucoin:"):
                try:
                    turnover[(rid, path)] = kucoin_turnover(sym, r["first"], r["last"])["turnover_usd"]
                except Exception:  # noqa: BLE001
                    pass
    hedge = {}
    if args.hedge:
        import hedge_check
        tokens = sorted({(rid.split("|")[0] if "|" in rid else rid.split(":")[1].split("-")[0].split("_")[0].replace("USDT", "")).upper()
                         for rid, _, _ in rows})
        venues = hedge_check.listings()
        for t in tokens:
            hits = [n for n, lst in venues.items() if "__error__" not in lst and any(
                k in lst for k in (t, f"1000{t}", f"k{t}", f"1000000{t}"))]
            hedge[t] = hits
    lines = ["| route | window (UTC) | h | engine cell: trades / decided / delivered (kept) | wins | still 6 s | gate | "
             "arrival fill | strict | 1 s cadence | net $500 | net $1,000 | net $2,000 | token MTM low..high | "
             "turnover share | perp venues | data |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for rid, r, path in sorted(rows, key=lambda x: -(x[1]["cells"].get("engine", {}).get("delivered") or 0)):
        c = r["cells"]
        e = c.get("engine", {})
        tok = (rid.split("|")[0] if "|" in rid else rid.split(":")[1]).upper()
        base_tok = tok.split("-")[0].split("_")[0].replace("USDT", "") if "|" not in rid else tok
        tv = turnover.get((rid, path))
        share = f"{e.get('notional', 0) / tv * 100:.1f}%" if tv else "n/a"
        arr = c.get("arrive", {}).get("arrived")
        strict = c.get("strict", {}).get("strict")
        one = c.get("one_second", {}).get("delivered")
        inv = {b: c.get(f"inv_{b}", {}) for b in (500, 1000, 2000)}
        mtm = inv[1000]
        lines.append(
            f"| {rid} | {utc(r['first'])}-{utc(r['last'])} | {r['hours']:.1f} | {e.get('trades', 0)} / {usd(e.get('decided'))} / "
            f"{usd(e.get('delivered'))} ({(e.get('kept') or 0) * 100:.0f}%) | {e.get('wins', 0)} | {e.get('still_6s', 0):.0%} | "
            f"{'PASS' if e.get('pass') else 'fail'} | {usd(arr)} | {usd(strict)} | {usd(one)} | "
            + " | ".join(f"{usd(inv[b].get('net'))} ({inv[b].get('transfers', 0)})" for b in (500, 1000, 2000))
            + f" | {usd(mtm.get('token_mtm_lo'))}..{usd(mtm.get('token_mtm_hi'))} | {share} | "
            f"{', '.join(hedge.get(base_tok, [])) or ('none' if args.hedge else 'n/a')} | {Path(path).name} |")
    out = "\n".join(lines)
    out += f"\n\n{len(quiet)} recorded route(s) made no trade in any cell: " + "; ".join(
        f"{rid} ({r['hours']:.1f} h)" for rid, r, _ in quiet)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(out)


if __name__ == "__main__":
    main()
