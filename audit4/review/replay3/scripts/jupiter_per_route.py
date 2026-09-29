"""Per-ROUTE Jupiter excess, as audit3/replay/jupiter_match.py computes it
per MINT (against the first two-point route of the mint), but against each
route's own replay model (its own assumed pool fee and TVL). run_batch
applies the mint's excess to every route on that mint; the model part
differs between routes, so the corrected pool leg differs from the
executable price by (model_source - model_route).

    venv/Scripts/python.exe audit4/review/replay3/scripts/jupiter_per_route.py
    -> results/jupiter_per_route.json {route_id: [excess_buy, excess_sell, source_route, n]}
"""

import bisect
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
RES = Path(__file__).resolve().parents[1] / "results"
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
import replay3 as R  # noqa: E402
from run_replay import safe_name  # noqa: E402

rec = ROOT / "audit3/recordings/b1"
specs = json.loads((rec / "specs.json").read_text())
mint_routes: dict = {}
for s in specs:
    if s["chain"] == "solana":
        mint_routes.setdefault(s["base_address"], []).append(s["route_id"])
source = {v["mint"]: v["route"] for v in json.loads((ROOT / "audit3/replay/results/jupiter_excess.json").read_text())
          ["summary"].values() if abs(v["usd"] - 100) < 1e-6}
traded = set((RES / "b1_traded_ids.txt").read_text().split())
samples = [json.loads(l) for l in open(ROOT / "audit3/replay/results/jupiter_check.jsonl", encoding="utf-8") if l.strip()]
samples = [q for q in samples if q.get("buy_px") and q.get("sell_px") and abs(q["usd"] - 100) < 1e-6]
out = {}
for mint, src in source.items():
    for rid in mint_routes.get(mint, []):
        if rid not in traded:
            continue
        rows = R.load(rec / "rows" / f"{safe_name(rid)}.jsonl").get(rid) or []
        times = [r.t for r in rows]
        xb, xs = [], []
        for q in samples:
            if q["mint"] != mint:
                continue
            got = {}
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
                pool = R.pool_of(row)
                if side == "buy":
                    base = R.cpmm_out(pool.rq, pool.rb, q["usd"], pool.fee)
                    got["b"] = (q["buy_px"] - q["usd"] / base) / row.reference * 1e4
                else:
                    oq = R.cpmm_out(pool.rb, pool.rq, q["tokens"], pool.fee)
                    got["s"] = (oq / q["tokens"] - q["sell_px"]) / row.reference * 1e4
            if len(got) == 2:
                xb.append(got["b"])
                xs.append(got["s"])
        if xb:
            out[rid] = [round(statistics.median(xb), 1), round(statistics.median(xs), 1), src, len(xb)]
            print(f"{rid[:55]:55} excess buy {out[rid][0]:+7.1f} sell {out[rid][1]:+7.1f} (n {len(xb)}) "
                  f"{'SOURCE' if rid == src else 'mint excess from ' + src[:30]}")
(RES / "jupiter_per_route.json").write_text(json.dumps(out, indent=1))
