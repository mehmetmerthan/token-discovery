"""Run the randomised engine-vs-reference comparison and write outputs/.

    venv/Scripts/python.exe -m audit4.phase1.run_compare --n 5000

(from the repository root). Writes outputs/cycles_summary.json and
outputs/cycles_worst.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import time

from . import harness as h

EDGES = ("thin_book", "thin_bridge", "small_pool", "tiny", "exact_book")
OUT = os.path.join(os.path.dirname(__file__), "outputs")


def run(n: int, n_edge: int, seed: int) -> dict:
    rng = random.Random(seed)
    groups: dict[str, list[dict]] = {}
    for topo in h.TOPOLOGIES:
        for d in h.DIRECTIONS:
            key = f"{topo}/{d}"
            rows = [h.compare(h.generate(rng, topo, d)) for _ in range(n)]
            for edge in EDGES:
                if edge == "thin_bridge" and topo != "triangular":
                    continue
                rows += [h.compare(h.generate(rng, topo, d, edge)) for _ in range(n_edge)]
            groups[key] = rows
        for side in ("bid", "ask"):
            key = f"{topo}/maker_{side}"
            groups[key] = [h.compare_maker(h.generate(rng, topo, "buy_cex_sell_dex"), side, rng)
                           for _ in range(n // 2)]
    return groups


def summarise(groups: dict[str, list[dict]]) -> dict:
    out = {}
    for key, rows in groups.items():
        both = [r for r in rows if r["engine_ok"] and r["ref_ok"]]
        disagree = [r for r in rows if r["engine_ok"] != r["ref_ok"]]
        def mx(field):
            vals = [r[field] for r in both if r.get(field) is not None]
            return max(vals) if vals else 0.0
        labels = {}
        for r in rows:
            lab = labels.setdefault(r["label"], {"cases": 0, "both_ok": 0, "both_abort": 0,
                                                 "disagree": 0})
            lab["cases"] += 1
            if r["engine_ok"] and r["ref_ok"]:
                lab["both_ok"] += 1
            elif not r["engine_ok"] and not r["ref_ok"]:
                lab["both_abort"] += 1
            else:
                lab["disagree"] += 1
        out[key] = {
            "cases": len(rows),
            "both_executed": len(both),
            "both_aborted": sum(1 for r in rows if not r["engine_ok"] and not r["ref_ok"]),
            "abort_disagreements": len(disagree),
            "disagreement_examples": disagree[:5],
            "profitable_in_ref": sum(1 for r in both if r["ref_profit"] > 0),
            "max_abs_diff_usd": mx("abs_diff"),
            "max_diff_ppm_of_notional": mx("ppm_of_notional"),
            "max_rel_diff_of_profit": mx("rel_diff"),
            "max_usd_in_diff": mx("usd_in_diff"),
            "max_usd_out_diff": mx("usd_out_diff"),
            "max_dex_amount_in_rel": mx("dex_in_rel"),
            "max_cex_fee_diff_usd": mx("cex_fee_diff"),
            "max_gas_diff_usd": mx("gas_diff"),
            "fills_inconsistent": sum(1 for r in both if r.get("fills_consistent") is False),
            "ledger_residual_bps_max_abs": max(
                (abs(r["ledger_residual_bps"]) for r in both if "ledger_residual_bps" in r),
                default=0.0),
            "ledger_residual_bps_abs_p50_p90_p99": _pcts(
                [abs(r["ledger_residual_bps"]) for r in both if "ledger_residual_bps" in r]),
            "ledger_residual_bps_abs_p50_p90_p99_notional_10_300": _pcts(
                [abs(r["ledger_residual_bps"]) for r in both
                 if "ledger_residual_bps" in r and 10 <= r["notional"] <= 300]),
            "by_label": labels,
            "abort_reasons_engine": _count(r["engine_reason"] for r in rows if not r["engine_ok"]),
        }
    return out


def _pcts(vals):
    if not vals:
        return None
    vals = sorted(vals)
    pick = lambda q: vals[min(len(vals) - 1, int(q * (len(vals) - 1)))]  # noqa: E731
    return [round(pick(0.5), 4), round(pick(0.9), 4), round(pick(0.99), 4)]


def _count(items):
    c = {}
    for i in items:
        c[i] = c.get(i, 0) + 1
    return c


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--n-edge", type=int, default=400)
    ap.add_argument("--seed", type=int, default=20260929)
    a = ap.parse_args()
    t0 = time.time()
    groups = run(a.n, a.n_edge, a.seed)
    summary = summarise(groups)
    os.makedirs(OUT, exist_ok=True)
    meta = {"n_random_per_taker_group": a.n, "n_per_edge": a.n_edge, "seed": a.seed,
            "seconds": round(time.time() - t0, 1)}
    with open(os.path.join(OUT, "cycles_summary.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "groups": summary}, f, indent=1, default=str)
    worst = []
    for key, rows in groups.items():
        both = [r for r in rows if r["engine_ok"] and r["ref_ok"]]
        both.sort(key=lambda r: -r["abs_diff"])
        worst += both[:10]
    with open(os.path.join(OUT, "cycles_worst.csv"), "w", newline="", encoding="utf-8") as f:
        fields = sorted({k for r in worst for k in r})
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(worst)
    total = sum(v["cases"] for v in summary.values())
    print(json.dumps(meta), "total cases", total)
    for key, v in summary.items():
        print(f"{key:36s} cases {v['cases']:6d} exec {v['both_executed']:6d} "
              f"abort-disagree {v['abort_disagreements']:3d} max|d| ${v['max_abs_diff_usd']:.3e} "
              f"max {v['max_diff_ppm_of_notional']:.3e} ppm  fee|d| {v['max_cex_fee_diff_usd']:.2e} "
              f"resid {v['ledger_residual_bps_max_abs']:.3f} bps")


if __name__ == "__main__":
    main()
