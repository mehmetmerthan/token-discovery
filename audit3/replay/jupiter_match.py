"""Match executable Jupiter quotes to the recorder's aggregate price and to
what the replay charges for the same swap.

    python audit3/replay/jupiter_match.py audit3/recordings/b1 audit3/replay/results/jupiter_check.jsonl \
        [--out audit3/replay/results/jupiter_excess.json]

For each quote sample (jupiter_check.py): the recorded row for a route on
the same mint nearest in time (within 3 s), its aggregate price ``ref`` and
the replay's pool for that row (``replay3.pool_of``: synthetic reserves
implied by the row's slippage figure, the assumed pool fee). Reported per
mint and size, as medians over the samples:

* buy_vs_ref / sell_vs_ref: executable price against the aggregate price;
* model_buy_vs_ref / model_sell_vs_ref: the replay's price for the same
  swap against the same aggregate price;
* excess_buy / excess_sell: how much worse the executable price is than
  the replay's (positive = the replay is optimistic), in bps of ``ref``.

The excess per mint is what a Solana route's pool leg should carry on top
of the replay's model (``Cell.dex_extra_bps``).
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import replay3 as R  # noqa: E402
from run_replay import safe_name  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("quotes")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    rec = Path(args.recording)
    specs = json.loads((rec / "specs.json").read_text())
    by_mint: dict = {}
    for s in specs:
        if s["chain"] == "solana" and s["strategy"] == "two_point":
            by_mint.setdefault(s["base_address"], []).append(s["route_id"])
    samples = [json.loads(l) for l in open(args.quotes, encoding="utf-8") if l.strip()]
    samples = [q for q in samples if q.get("buy_px") and q.get("sell_px")]
    rows_cache: dict = {}
    out: dict = {}
    for q in samples:
        rids = by_mint.get(q["mint"]) or []
        if not rids:
            continue
        rid = rids[0]
        if rid not in rows_cache:
            data = R.load(rec / "rows" / f"{safe_name(rid)}.jsonl")
            rows = data.get(rid) or []
            rows_cache[rid] = (rows, [r.t for r in rows])
        rows, times = rows_cache[rid]
        if not rows:
            continue
        res = {}
        for side, t in (("buy", q["t_buy"]), ("sell", q["t_sell"])):
            k = bisect.bisect_left(times, t)
            best = None
            for j in (k - 1, k):
                if 0 <= j < len(rows) and abs(times[j] - t) <= 3.0:
                    if best is None or abs(times[j] - t) < abs(times[best] - t):
                        best = j
            if best is None:
                break
            row = rows[best]
            ref = row.reference
            pool = R.pool_of(row)
            if side == "buy":
                base = R.cpmm_out(pool.rq, pool.rb, q["usd"], pool.fee)
                model = q["usd"] / base
                exe = q["buy_px"]
                res["buy_vs_ref"] = (exe / ref - 1) * 1e4
                res["model_buy_vs_ref"] = (model / ref - 1) * 1e4
                res["excess_buy"] = (exe - model) / ref * 1e4
            else:
                out_q = R.cpmm_out(pool.rb, pool.rq, q["tokens"], pool.fee)
                model = out_q / q["tokens"]
                exe = q["sell_px"]
                res["sell_vs_ref"] = (exe / ref - 1) * 1e4
                res["model_sell_vs_ref"] = (model / ref - 1) * 1e4
                res["excess_sell"] = (model - exe) / ref * 1e4
                res["ref_age_s"] = row.obs_age
        if len(res) < 7:
            continue
        key = f"{q['mint']}|{int(q['usd'])}"
        o = out.setdefault(key, {"mint": q["mint"], "usd": q["usd"], "route": rid, "n": 0, "samples": []})
        o["n"] += 1
        o["samples"].append({**res, "round_trip_bps": q.get("round_trip_bps"), "t": q["t_buy"]})
    summary = {}
    for key, o in sorted(out.items()):
        s = o["samples"]
        med = {k: round(statistics.median(x[k] for x in s), 1) for k in
               ("buy_vs_ref", "sell_vs_ref", "model_buy_vs_ref", "model_sell_vs_ref", "excess_buy", "excess_sell",
                "round_trip_bps")}
        summary[key] = {"mint": o["mint"], "usd": o["usd"], "route": o["route"], "n": o["n"], **med}
        print(f"{o['route'][:34]:34} ${o['usd']:>4.0f} n={o['n']:3d}  exe buy {med['buy_vs_ref']:+6.0f} sell "
              f"{med['sell_vs_ref']:+6.0f} | model buy {med['model_buy_vs_ref']:+6.0f} sell {med['model_sell_vs_ref']:+6.0f}"
              f" | excess buy {med['excess_buy']:+6.0f} sell {med['excess_sell']:+6.0f} | round trip "
              f"{med['round_trip_bps']:+6.0f} bps")
    if args.out:
        Path(args.out).write_text(json.dumps({"summary": summary, "detail": out}, indent=1))


if __name__ == "__main__":
    main()
