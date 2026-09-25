"""Realised funding carry from funding_raw.json (Binance + Bybit, BTC/ETH/SOL
USDT perpetuals, 179 days ending 2026-09-25 00:00 UTC).

Carry = long spot + short perp; the short perp RECEIVES funding when the rate
is positive.  Realised carry on notional = sum of the 8-hour rates over the
window.  APR = sum * 365 / days.

Usage: analyse_funding.py [tbill_apr_pct]
Writes funding_summary.json.
"""
import json
import os
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
d = json.load(open(os.path.join(HERE, "funding_raw.json"), encoding="utf-8"))
DAYS = d["days"]
tbill = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0

# Round-trip cost of putting the carry on and off, % of notional.
# Each leg is a taker trade on spot and on the perp, at entry and at exit.
COSTS = {
    "binance_vip0_no_discount": {"spot_taker": 0.10, "perp_taker": 0.05},
    "binance_vip0_bnb": {"spot_taker": 0.075, "perp_taker": 0.045},
    "kucoin_vip0_no_discount": {"spot_taker": 0.10, "perp_taker": 0.06},
    "kucoin_vip0_kcs": {"spot_taker": 0.08, "perp_taker": 0.048},
}
for k, v in COSTS.items():
    v["round_trip_pct"] = 2 * (v["spot_taker"] + v["perp_taker"])

out = {"window_start": d["start"], "window_end": d["end"], "days": DAYS,
       "fetched_at": d["fetched_at"], "tbill_apr_pct_assumed": tbill,
       "tbill_period_pct": tbill * DAYS / 365.0, "per_symbol": {}, "costs": COSTS}


def stats(rows):
    rates = [r["rate"] for r in rows]
    n = len(rates)
    s = sum(rates)
    ts = [r["t"] for r in rows]
    # gaps in the 8h grid
    gaps = 0
    for a, b in zip(ts, ts[1:]):
        if abs((b - a) - 8 * 3600 * 1000) > 60 * 1000:
            gaps += 1
    monthly = {}
    for r in rows:
        m = datetime.fromtimestamp(r["t"] / 1000, tz=timezone.utc).strftime("%Y-%m")
        monthly[m] = monthly.get(m, 0.0) + r["rate"]
    return {
        "n_periods": n,
        "expected_periods": DAYS * 3,
        "grid_gaps": gaps,
        "first": datetime.fromtimestamp(ts[0] / 1000, tz=timezone.utc).isoformat(),
        "last": datetime.fromtimestamp(ts[-1] / 1000, tz=timezone.utc).isoformat(),
        "sum_pct": 100 * s,
        "apr_pct": 100 * s * 365.0 / DAYS,
        "mean_8h_bps": 1e4 * s / n if n else None,
        "share_positive": sum(1 for x in rates if x > 0) / n if n else None,
        "max_8h_bps": 1e4 * max(rates) if rates else None,
        "min_8h_bps": 1e4 * min(rates) if rates else None,
        "monthly_pct": {k: 100 * v for k, v in sorted(monthly.items())},
    }


for ex in ("binance", "bybit"):
    for sym, rows in d[ex].items():
        out["per_symbol"][f"{ex}:{sym}"] = stats(rows)

# equal-weight across the three majors, per exchange
for ex in ("binance", "bybit"):
    aprs = [out["per_symbol"][f"{ex}:{s}"]["apr_pct"] for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]
    sums = [out["per_symbol"][f"{ex}:{s}"]["sum_pct"] for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")]
    ew_sum = sum(sums) / 3
    ew_apr = sum(aprs) / 3
    net = {}
    for k, c in COSTS.items():
        # one round trip over the window, full notional; period net and APR
        net_period = ew_sum - c["round_trip_pct"]
        net[k] = {"net_period_pct_100pct_notional": net_period,
                  "net_apr_pct_100pct_notional": net_period * 365.0 / DAYS,
                  "net_apr_pct_75pct_notional": 0.75 * net_period * 365.0 / DAYS}
    out[f"{ex}_equal_weight"] = {"gross_sum_pct": ew_sum, "gross_apr_pct": ew_apr,
                                 "net_after_one_round_trip": net,
                                 "vs_tbill_apr_pct": ew_apr - tbill}

# Binance vs Bybit agreement per symbol
agree = {}
for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
    a = {r["t"] // 60000: r["rate"] for r in d["binance"][s]}
    b = {r["t"] // 60000: r["rate"] for r in d["bybit"][s]}
    common = sorted(set(a) & set(b))
    diffs = [a[t] - b[t] for t in common]
    agree[s] = {"common_periods": len(common),
                "sum_diff_bps": 1e4 * sum(diffs),
                "max_abs_diff_8h_bps": 1e4 * max(abs(x) for x in diffs) if diffs else None}
out["binance_vs_bybit"] = agree

with open(os.path.join(HERE, "funding_summary.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, indent=1)

print(f"window {d['start']} .. {d['end']} ({DAYS} d); T-bill assumed {tbill:.2f}% APR = {out['tbill_period_pct']:.2f}% for the period")
print(f"{'series':18s} {'n':>4s} {'gaps':>4s} {'sum%':>7s} {'APR%':>7s} {'mean8h bps':>10s} {'pos%':>5s} {'max bps':>8s} {'min bps':>8s}")
for k, v in out["per_symbol"].items():
    print(f"{k:18s} {v['n_periods']:4d} {v['grid_gaps']:4d} {v['sum_pct']:7.3f} {v['apr_pct']:7.2f} {v['mean_8h_bps']:10.3f} "
          f"{100*v['share_positive']:5.1f} {v['max_8h_bps']:8.2f} {v['min_8h_bps']:8.2f}")
for ex in ("binance", "bybit"):
    e = out[f"{ex}_equal_weight"]
    print(f"{ex} equal-weight gross: {e['gross_sum_pct']:.3f}% period = {e['gross_apr_pct']:.2f}% APR  (T-bill {tbill:.2f}%: {e['vs_tbill_apr_pct']:+.2f} pts)")
    for k, n in e["net_after_one_round_trip"].items():
        print(f"   net after 1 round trip @ {k:26s} ({COSTS[k]['round_trip_pct']:.3f}% of notional): "
              f"{n['net_apr_pct_100pct_notional']:.2f}% APR at 100% notional, {n['net_apr_pct_75pct_notional']:.2f}% at 75%")
print("monthly (binance, % of notional):")
for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
    print("  ", s, {k: round(v, 3) for k, v in out["per_symbol"][f"binance:{s}"]["monthly_pct"].items()})
print("binance vs bybit:", json.dumps(agree))
