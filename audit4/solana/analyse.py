"""Price the Solana trigger records (audit4/solana/trigger.py) with this audit's rules.

    venv/Scripts/python.exe audit4/solana/analyse.py audit4/solana/day1.jsonl [...] [--gas 0.02] [--json out.json]

For each trigger, the dollar result of four orderings of the two legs:
  instant    exchange leg on the book at the trigger, pool leg at quote 1 (same moment);
  cex_first  exchange leg on the book when quote 1 returned, pool leg at quote 2 (+2 s, landing);
  live       pool leg at quote 2 (swap first, lands +2 s), then one IOC on the book after it,
             limited to the decided worst level +/- 25 bps, the rest through the book;
  model      the aggregate-price model that fired the trigger.
buy_cex: buy qty on the exchange asks, sell qty for USDC on Jupiter.
buy_dex: spend the notional USDC on Jupiter, sell what it returns on the exchange bids.
Per route: triggers, episodes counted by the harness, mean and positive share per ordering,
and an episode-scaled estimate (mean over triggers that opened their episode x episodes).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def walk(levels, qty):
    left, val, worst = qty, 0.0, None
    for p, s in levels:
        if left <= 1e-15:
            break
        take = min(s, left)
        val += take * p
        left -= take
        worst = p
    return qty - max(left, 0.0), val, worst


def walk_limit(levels, qty, limit, side):
    left, val = qty, 0.0
    for p, s in levels:
        if left <= 1e-15:
            break
        if (side == "buy" and p > limit) or (side == "sell" and p < limit):
            break
        take = min(s, left)
        val += take * p
        left -= take
    return qty - max(left, 0.0), val


def money(x):
    s = f"{abs(x):,.2f}"
    return f"-${s}" if x < 0 else f"${s}"


def price(rec, gas):
    """Returns {ordering: dollars or None}."""
    d = rec["direction"]
    fee = rec["taker"]
    b0, b1, b2 = rec.get("book0"), rec.get("book1"), rec.get("book2")
    q1, q2 = rec.get("q1") or {}, rec.get("q2") or {}
    out = {"model": rec.get("model_profit")}
    if d == "buy_cex":
        qty = rec["qty"]

        def cex_cost(book):
            if not book:
                return None
            f, v, _ = walk(book[1], qty)
            return v * (1 + fee) if f >= qty * (1 - 1e-9) else None
        # decided worst level (for the live IOC limit)
        _, _, worst0 = walk(b0[1], qty) if b0 else (0, 0, None)
        c0, c1 = cex_cost(b0), cex_cost(b1)
        out["instant"] = (q1["out"] - c0 - gas) if ("out" in q1 and c0 is not None) else None
        out["cex_first"] = (q2["out"] - c1 - gas) if ("out" in q2 and c1 is not None) else None
        if "out" in q2 and b2 and worst0:
            f, v = walk_limit(b2[1], qty, worst0 * 1.0025, "buy")
            rest = qty - f
            if rest > 1e-12:
                asks_left = []
                took = f
                for p, s in b2[1]:
                    if took >= s:
                        took -= s
                        continue
                    asks_left.append((p, s - took))
                    took = 0.0
                f2, v2, _ = walk(asks_left, rest)
                if f2 < rest:
                    v2 += (rest - f2) * (asks_left[-1][0] if asks_left else worst0) * 1.02
                v += v2
            out["live"] = q2["out"] - v * (1 + fee) - gas
        else:
            out["live"] = None
    else:
        usd_in = rec["amount_in_units"] / 1e6

        def cex_proceeds(book, tokens):
            if not book:
                return None
            f, v, _ = walk(book[0], tokens)
            return v * (1 - fee) if f >= tokens * (1 - 1e-9) else None
        _, _, worst0 = walk(b0[0], rec["qty"]) if b0 else (0, 0, None)
        if "out" in q1:
            p0 = cex_proceeds(b0, q1["out"])
            out["instant"] = (p0 - usd_in - gas) if p0 is not None else None
        else:
            out["instant"] = None
        if "out" in q2:
            p1 = cex_proceeds(b1, q2["out"])
            out["cex_first"] = (p1 - usd_in - gas) if p1 is not None else None
            if b2 and worst0:
                tok = q2["out"]
                f, v = walk_limit(b2[0], tok, worst0 * (1 - 0.0025), "sell")
                rest = tok - f
                if rest > 1e-12:
                    bids_left = []
                    took = f
                    for p, s in b2[0]:
                        if took >= s:
                            took -= s
                            continue
                        bids_left.append((p, s - took))
                        took = 0.0
                    f2, v2, _ = walk(bids_left, rest)
                    if f2 < rest:
                        v2 += (rest - f2) * (bids_left[-1][0] if bids_left else worst0) * 0.98
                    v += v2
                out["live"] = v * (1 - fee) - usd_in - gas
            else:
                out["live"] = None
        else:
            out["cex_first"] = out["live"] = None
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--gas", type=float, default=0.02)
    ap.add_argument("--min-edge", type=float, default=30.0, help="only triggers with model edge above this (bps)")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    per = defaultdict(lambda: defaultdict(list))
    first = defaultdict(lambda: defaultdict(list))
    episodes = defaultdict(int)
    meta = {}
    for f in a.files:
        cpath = Path(f).with_suffix(".counts.json")
        if cpath.exists():
            c = json.loads(cpath.read_text(encoding="utf-8"))
            for rid, v in (c.get("firing") or {}).items():
                episodes[rid] += int(v[1])
        for line in open(f, encoding="utf-8"):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("edge_bps", 0.0) < a.min_edge:
                continue
            rid = rec["route"]
            meta[rid] = (rec.get("venue"), rec.get("symbol"))
            pr = price(rec, a.gas)
            for k, v in pr.items():
                if v is not None:
                    per[rid][k].append(v)
                    if rec.get("episode_age_s", 99) <= 1.5:
                        first[rid][k].append(v)
    rows = []
    for rid, d in per.items():
        n = len(d.get("instant", []))
        row = {"route": rid, "venue": meta[rid][0], "triggers": n, "episodes": episodes.get(rid, 0)}
        for k in ("model", "instant", "cex_first", "live"):
            xs = d.get(k, [])
            row[f"{k}_sum"] = sum(xs)
            row[f"{k}_mean"] = statistics.mean(xs) if xs else None
            row[f"{k}_pos"] = (sum(1 for x in xs if x > 0) / len(xs)) if xs else None
            fx = first[rid].get(k, [])
            row[f"{k}_first_mean"] = statistics.mean(fx) if fx else None
            row[f"{k}_episode_est"] = (statistics.mean(fx) * episodes.get(rid, 0)) if fx else None
        rows.append(row)
    rows.sort(key=lambda r: -(r["cex_first_sum"] or 0))
    print(f"{len(rows)} routes, {sum(r['triggers'] for r in rows)} triggers (edge >= {a.min_edge} bps)")
    print("| route | venue | triggers | episodes | model sum | instant sum | cex_first sum (pos %) | live sum (pos %) | cex_first episode est |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        def pc(x):
            return "-" if x is None else f"{100 * x:.0f}%"
        est = r["cex_first_episode_est"]
        print(f"| {r['route'][:50]} | {r['venue']} | {r['triggers']} | {r['episodes']} | {money(r['model_sum'])} | "
              f"{money(r['instant_sum'])} | {money(r['cex_first_sum'])} ({pc(r['cex_first_pos'])}) | "
              f"{money(r['live_sum'])} ({pc(r['live_pos'])}) | {'-' if est is None else money(est)} |")
    tot = {k: sum(r[f"{k}_sum"] for r in rows) for k in ("model", "instant", "cex_first", "live")}
    print("totals over sampled triggers: " + ", ".join(f"{k} {money(v)}" for k, v in tot.items()))
    if a.json:
        Path(a.json).write_text(json.dumps(rows, indent=0), encoding="utf-8")


if __name__ == "__main__":
    main()
