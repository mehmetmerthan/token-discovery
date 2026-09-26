"""Phase 2(a): what the engine run flagged, priced, dropped, traded, and what
the market would actually have delivered (the shadow checks).

    python audit3/analyse_engine.py audit3/engine_full > audit3/engine_full_analysis.txt

Reads the engine's own outputs (trades.jsonl, report.json when present) and
audit3/run_engine.py's logs (audit_ticks.jsonl, audit_cycles.jsonl,
audit_verify.jsonl). KuCoin's clock ran 0.66 s ahead of this machine
(audit3/phase1/fees_gas_clock.txt); book ages are corrected by it.
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

CLOCK_SKEW_MS = 659  # KuCoin minus local, measured 2026-09-26


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(q * (len(s) - 1)))]


def token(rid: str) -> str:
    return rid.split("|")[0]


def load(path: Path) -> list:
    if not path.exists():
        return []
    out = []
    with path.open() as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def main(run_dir: str) -> None:
    d = Path(run_dir)
    ticks = load(d / "audit_ticks.jsonl")
    cycles = load(d / "audit_cycles.jsonl")
    verify = load(d / "audit_verify.jsonl")
    trades = load(d / "trades.jsonl")
    routes = {r["route_id"]: r for r in load(d / "routes_at_start.jsonl")}
    if not ticks:
        print("no ticks")
        return
    t0, t1 = ticks[0]["ts"], ticks[-1]["ts"]
    hours = (t1 - t0) / 3600
    print(f"RUN {d}: {len(ticks):,} ticks, {utc(t0)} -> {utc(t1)} UTC, {hours:.2f} h; "
          f"{len(routes)} routes simulated")
    durs = [t["dur"] for t in ticks]
    print(f"tick duration: median {statistics.median(durs):.2f} s, p90 {pct(durs, 0.9):.2f} s, "
          f"max {max(durs):.2f} s; cadence {hours * 3600 / max(1, len(ticks)):.2f} s per tick")

    # -- flagged / evaluated / dropped ------------------------------------
    flagged = Counter()
    stale_repeat = Counter()
    evaluated = Counter()
    dropped = Counter()
    drop_reason = Counter()
    outcomes = defaultdict(Counter)
    per_hour_flags = Counter()
    n_flag = []
    for t in ticks:
        hour = datetime.fromtimestamp(t["ts"], tz=timezone.utc).hour
        k = 0
        for rid, reason, edge in t["flagged"]:
            if reason == "stale repeat":
                stale_repeat[rid] += 1
            else:
                flagged[rid] += 1
                k += 1
        n_flag.append(k)
        per_hour_flags[hour] += k
        for rid, nrec, src, moved in t["evaluated"]:
            evaluated[rid] += 1
            for m in moved:
                outcomes[rid][m] += 1
        for rid, why in t["dropped"]:
            dropped[rid] += 1
            drop_reason[why] += 1
    total_flag = sum(flagged.values())
    print(f"\nflagged route-ticks: {total_flag:,} over {len(flagged)} routes (median {statistics.median(n_flag):.0f} "
          f"per tick, max {max(n_flag)}); evaluated {sum(evaluated.values()):,}; dropped "
          f"{sum(dropped.values()):,} ({dict(drop_reason)}); 'stale repeat' screens {sum(stale_repeat.values()):,}")
    never = sorted(set(routes) - set(flagged))
    print(f"routes never flagged: {len(never)}")
    blocked = sorted(r for r in dropped if drop_reason and dropped[r] == flagged.get(r))
    print(f"routes flagged but never priced (all flags dropped): {len(blocked)}: "
          + ", ".join(sorted({token(r) + ('/' + r.split('|')[2].split(':')[0]) for r in blocked})))

    # -- positive net edge at the touch -------------------------------------
    pos = defaultdict(list)
    for t in ticks:
        for rid, direction, notional, profit, bps, gap in t.get("net_pos", []):
            pos[(rid, direction)].append((t["ts"], notional, profit, bps, gap))
    print(f"\nPOSITIVE NET EDGE AT THE TOUCH (engine's own cycle pricing, chain-confirmed pool, "
          f"raw book): {len(pos)} route-directions on {len({k[0] for k in pos})} routes")
    print(f"{'route':58} {'dir':8} {'ticks':>6} {'share':>6} {'med $':>7} {'med N':>7} "
          f"{'med bps':>8} {'max $':>7} {'sum $/h':>8}")
    for (rid, direction), rows in sorted(pos.items(), key=lambda kv: -len(kv[1])):
        profits = [r[2] for r in rows]
        # per-tick sums double count a standing gap; "sum $/h" is an upper
        # bound for a route that could re-take the same touch every tick
        print(f"{rid[:58]:58} {direction[:8]:8} {len(rows):6d} {len(rows) / len(ticks):6.3f} "
              f"{statistics.median(profits):7.3f} {statistics.median(r[1] for r in rows):7.1f} "
              f"{statistics.median(r[3] for r in rows):8.1f} {max(profits):7.3f} "
              f"{sum(profits) / hours if hours else 0:8.2f}")

    # -- priced cycles and trades -------------------------------------------
    print(f"\nPRICED TAKER CYCLES: {len(cycles)} on {len({c['route'] for c in cycles})} routes")
    by_route = defaultdict(list)
    for c in cycles:
        by_route[c["route"]].append(c)
    print(f"{'route':58} {'cycles':>6} {'dec>0':>6} {'booked':>6} {'dec $':>8} {'booked $':>9}  outcomes")
    for rid, cs in sorted(by_route.items(), key=lambda kv: -len(kv[1])):
        oc = Counter(o for c in cs for o in c["outcome"])
        booked = [b for c in cs for b in c["booked"]]
        print(f"{rid[:58]:58} {len(cs):6d} {sum(1 for c in cs if c['decided_profit'] > 0):6d} "
              f"{len(booked):6d} {sum(c['decided_profit'] for c in cs if c['booked']):8.2f} "
              f"{sum(booked):9.2f}  {dict(oc.most_common(4))}")
    gross = sum(t["profit_usd"] for t in trades)
    print(f"\nTRADES (trades.jsonl): {len(trades)} on {len({t['route_id'] for t in trades})} routes, "
          f"gross ${gross:.2f}")

    # -- shadow checks -------------------------------------------------------
    print("\nSHADOW CHECKS (what the market showed at +0/+1/+2/+6 s after the decision)")
    rows = []
    for v in verify:
        if v.get("skipped") or not v.get("checks"):
            continue
        ch = {c["delay"]: c for c in v["checks"]}
        c2 = ch.get(2.0) or {}
        c6 = ch.get(6.0) or {}
        c0 = ch.get(0.0) or {}
        rows.append({
            "route": v["route"], "booked": sum(v.get("booked") or []), "was_booked": bool(v.get("booked")),
            "decided": v.get("decided") or 0.0,
            "d2": c2.get("delivered_less_impact"), "d6": c6.get("delivered_less_impact"),
            "cex0": c0.get("cex_only_profit"), "dex2": c2.get("dex_only_profit"),
            "stand0": c0.get("standing_exact"), "stand1": (ch.get(1.0) or {}).get("standing_exact"),
            "better0": c0.get("standing_better"),
            "t_pool2": c2.get("t_pool"), "t_book0": c0.get("t_book"),
        })
    booked = [r for r in rows if r["was_booked"]]
    for label, sel in (("booked trades", booked), ("priced but declined", [r for r in rows if not r["was_booked"]])):
        ok = [r for r in sel if r["d2"] is not None]
        if not sel:
            continue
        print(f"  {label}: {len(sel)} (with a +2 s pool read: {len(ok)}); decided ${sum(r['decided'] for r in ok):.2f}, "
              f"engine booked ${sum(r['booked'] for r in ok):.2f}, market at +2 s ${sum(r['d2'] for r in ok):.2f}, "
              f"at +6 s ${sum(r['d6'] for r in ok if r['d6'] is not None):.2f}; taken levels still at their price "
              f"+0.3 s {statistics.mean([r['stand0'] for r in sel if r['stand0'] is not None] or [0]):.2f}, "
              f"+1 s {statistics.mean([r['stand1'] for r in sel if r['stand1'] is not None] or [0]):.2f}")
    per = defaultdict(list)
    for r in booked:
        per[r["route"]].append(r)
    print(f"  {'route':58} {'n':>4} {'decided':>8} {'booked':>8} {'mkt+2s':>8} {'mkt+6s':>8} {'stand+0':>7}")
    for rid, rs in sorted(per.items(), key=lambda kv: -len(kv[1])):
        ok = [r for r in rs if r["d2"] is not None]
        print(f"  {rid[:58]:58} {len(rs):4d} {sum(r['decided'] for r in rs):8.2f} {sum(r['booked'] for r in rs):8.2f} "
              f"{sum(r['d2'] for r in ok):8.2f} {sum(r['d6'] for r in ok if r['d6'] is not None):8.2f} "
              f"{statistics.mean([r['stand0'] for r in rs if r['stand0'] is not None] or [0]):7.2f}")

    # -- what each guard declined, and what the market would have paid ----------
    reason_of = {}
    for c in cycles:
        key = (c["route"], round(c["decided_profit"], 6))
        reason_of[key] = [o for o in c["outcome"] if o.startswith(("declined", "rejected"))] or ["booked"]
    by_reason = defaultdict(list)
    for v in verify:
        if v.get("skipped") or not v.get("checks") or v.get("booked"):
            continue
        key = (v["route"], round(v.get("decided") or 0.0, 6))
        reason = ",".join(reason_of.get(key, ["unmatched"]))
        c2 = {c["delay"]: c for c in v["checks"]}.get(2.0) or {}
        if c2.get("delivered_less_impact") is not None:
            by_reason[reason].append((v.get("decided") or 0.0, c2["delivered_less_impact"]))
    if by_reason:
        print("\nDECLINED CYCLES BY GUARD: decided vs the market at +2 s (book and pool re-read)")
        for reason, xs in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
            print(f"  {reason:48} {len(xs):5d} cycles  decided ${sum(a for a, _ in xs):8.2f}  "
                  f"market ${sum(b for _, b in xs):8.2f}  positive at +2 s {sum(1 for _, b in xs if b > 0)}")

    # -- the drift model against the market -------------------------------------
    print("\nWHAT MOVED THE OUTCOME, per booked trade (sums per route):")
    print("  engine drift = booked - decided (what the drift model charged)")
    print("  pool at +2 s = the same cycle re-priced with only the pool read 2 s after the decision")
    print("  book at +0.3 s = re-priced with only the exchange book fetched right after the decision")
    print("  real order ~ decided + book effect at +0.3 s (the order's arrival) + pool effect at +2 s (the swap's landing)")
    print(f"  {'route':58} {'n':>3} {'decided':>8} {'eng drift':>9} {'pool+2s':>8} {'book+0.3s':>9} {'both+2s':>8} {'booked':>8} {'real order':>10}")
    tot = [0, 0.0, 0.0, 0.0, 0.0, 0.0]
    for rid, rs in sorted(per.items(), key=lambda kv: -len(kv[1])):
        ok = [r for r in rs if r["d2"] is not None and r["dex2"] is not None and r["cex0"] is not None]
        if not ok:
            continue
        dec = sum(r["decided"] for r in ok)
        eng = sum(r["booked"] - r["decided"] for r in ok)
        pool = sum(r["dex2"] - r["decided"] for r in ok)
        book = sum(r["cex0"] - r["decided"] for r in ok)
        both = sum(r["d2"] - r["decided"] for r in ok)
        tot = [tot[0] + len(ok), tot[1] + dec, tot[2] + eng, tot[3] + pool, tot[4] + book, tot[5] + both]
        print(f"  {rid[:58]:58} {len(ok):3d} {dec:8.2f} {eng:9.2f} {pool:8.2f} {book:9.2f} {both:8.2f} "
              f"{dec + eng:8.2f} {dec + pool + book:10.2f}")
    print(f"  {'ALL':58} {tot[0]:3d} {tot[1]:8.2f} {tot[2]:9.2f} {tot[3]:8.2f} {tot[4]:9.2f} {tot[5]:8.2f} "
          f"{tot[1] + tot[2]:8.2f} {tot[1] + tot[3] + tot[4]:10.2f}")

    # -- book ages -----------------------------------------------------------
    ages = [a + CLOCK_SKEW_MS for t in ticks for a in t.get("book_age_ms", {}).values()]
    fetch = [t["books_fetch_s"] for t in ticks if t.get("books_fetch_s")]
    if ages:
        print(f"\nBOOK AGE when the tick's batch completed (KuCoin timestamp to local time, +{CLOCK_SKEW_MS} ms "
              f"clock correction): median {statistics.median(ages) / 1000:.2f} s, p90 {pct(ages, 0.9) / 1000:.2f} s, "
              f"max {max(ages) / 1000:.2f} s; batch fetch median {statistics.median(fetch):.2f} s")
    print(f"\nflags by UTC hour: {dict(sorted(per_hour_flags.items()))}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "audit3/engine_full")
