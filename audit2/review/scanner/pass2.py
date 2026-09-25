"""Second pass over the compact extract: per-route aggregates and global
distributions the audit needs.  Reads audit2/review/scanner/rows.jsonl.

Writes:
  routes_agg.json   per (route_id, direction) aggregates
  globals.json      fee distributions, feed-vs-chain, quote scale, book lag
"""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(r"C:\Projects\Finance\token-discovery\audit2\review\scanner")


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    i = int(round((len(xs) - 1) * q))
    return xs[i]


def main() -> None:
    agg: dict[tuple[str, str], dict] = {}
    taker_by_venue: dict[str, Counter] = defaultdict(Counter)
    fee_source_by_venue: dict[str, Counter] = defaultdict(Counter)
    feed_vs_chain: list[float] = []
    feed_vs_chain_by_chain: dict[str, list[float]] = defaultdict(list)
    quote_scale: list[tuple[str, str, int, float, float, float | None, float | None]] = []
    book_lag: list[float] = []
    book_lag_by_venue: dict[str, list[float]] = defaultdict(list)
    dex_fee_sources = Counter()
    tax_sources = Counter()
    pending_reasons = Counter()
    confirm_failed_by_pool: dict[str, list[int]] = defaultdict(list)
    confirm_ok_by_pool: dict[str, list[int]] = defaultdict(list)
    open_by_source = Counter()
    gas_by_chain: dict[str, list[float]] = defaultdict(list)
    withdraw_fee_by_venue_chain: dict[tuple[str, str], list[float]] = defaultdict(list)
    zero_taker = Counter()
    n = 0
    with (HERE / "rows.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            r = json.loads(line)
            n += 1
            key = (r["route_id"], r["direction"])
            a = agg.get(key)
            if a is None:
                a = agg[key] = {
                    "route_id": r["route_id"], "direction": r["direction"], "venue": r["venue"],
                    "symbol": r["symbol"], "chain": r["chain"], "token": r["token"], "pool": r["pool"],
                    "dex": r["dex"], "labels": r["labels"], "identity": r["identity"], "transfers": r["transfers"],
                    "rows": 0, "open": 0, "pending": 0, "pending_reasons": Counter(), "blocked": Counter(),
                    "tax_sources": Counter(), "dex_fee_sources": Counter(), "price_sources": Counter(),
                    "gaps": [], "gaps_book": [], "nets": [], "open_nets": [], "samples_open": [],
                    "samples": [], "outlier": [], "symbol_outlier": [], "depth": [], "vol": [],
                    "taker_bps": [], "dex_fee_bps": [], "liq": [], "withdraw_fee_usd": [], "gas": [],
                    "feed_vs_chain": [], "identity_note_seen": False,
                }
            a["rows"] += 1
            a["samples"].append(r["sample"])
            a["gaps"].append(r["raw_gap_bps"])
            a["gaps_book"].append(r["raw_gap_bps_book"])
            a["nets"].append(r["best_net_usd"])
            a["outlier"].append(r["cex_vs_other_venues_bps"])
            a["symbol_outlier"].append(r["cex_vs_same_symbol_bps"])
            a["depth"].append(r["cex_depth_usd_within_gap"])
            a["vol"].append(r["vol24h_usd"])
            a["taker_bps"].append(r["taker_fee_bps"])
            a["dex_fee_bps"].append(r["dex_fee_bps"])
            a["liq"].append(r["liquidity_usd"])
            a["withdraw_fee_usd"].append(r["withdraw_fee_usd"])
            a["gas"].append(r["gas_usd"])
            a["tax_sources"][r["tax_source"]] += 1
            a["dex_fee_sources"][r["dex_fee_source"]] += 1
            src = str(r["dex_price_source"] or "feed").split("@")[0]
            a["price_sources"][src] += 1
            if r["blocked"]:
                a["blocked"][r["blocked"]] += 1
            if r["open"]:
                a["open"] += 1
                a["open_nets"].append(r["best_net_usd"])
                a["samples_open"].append(r["sample"])
                open_by_source[src] += 1
            if r["pending_confirm"]:
                a["pending"] += 1
                a["pending_reasons"][r["pending_reason"]] += 1
                pending_reasons[r["pending_reason"]] += 1
            c = r.get("confirm") or {}
            if "feed_vs_chain_bps" in c and c["feed_vs_chain_bps"] is not None:
                feed_vs_chain.append(c["feed_vs_chain_bps"])
                feed_vs_chain_by_chain[r["chain"]].append(c["feed_vs_chain_bps"])
                a["feed_vs_chain"].append(c["feed_vs_chain_bps"])
            pool_key = f"{r['chain']}:{r['pool']}"
            if c.get("chain_read") == "failed":
                confirm_failed_by_pool[pool_key].append(r["sample"])
            elif "kind" in c:
                confirm_ok_by_pool[pool_key].append(r["sample"])
            if c.get("quote_scale") is not None:
                s100 = (r["sizes"].get("100") or {}).get("net_usd")
                s1000 = (r["sizes"].get("1000") or {}).get("net_usd")
                quote_scale.append((r["route_id"], r["direction"], r["sample"], c["quote_size_usd"],
                                    c["quote_scale"], s100, s1000))
            taker_by_venue[r["venue"]][r["taker_fee_bps"]] += 1
            fee_source_by_venue[r["venue"]][r["fee_source"]] += 1
            if r["taker_fee_bps"] == 0:
                zero_taker[(r["venue"], r["symbol"])] += 1
            dex_fee_sources[r["dex_fee_source"]] += 1
            tax_sources[r["tax_source"]] += 1
            if r.get("book_ts") and r.get("ts"):
                lag = r["ts"] - float(r["book_ts"]) / 1000.0
                book_lag.append(lag)
                book_lag_by_venue[r["venue"]].append(lag)
            gas_by_chain[r["chain"]].append(r["gas_usd"])
            if r["withdraw_fee_usd"] is not None:
                withdraw_fee_by_venue_chain[(r["venue"], r["chain"])].append(r["withdraw_fee_usd"])

    out = []
    for key, a in agg.items():
        gaps = a["gaps"]
        out.append({
            "route_id": a["route_id"], "direction": a["direction"], "venue": a["venue"], "symbol": a["symbol"],
            "chain": a["chain"], "token": a["token"], "pool": a["pool"], "dex": a["dex"], "labels": a["labels"],
            "identity": a["identity"], "transfers": a["transfers"], "rows": a["rows"], "open": a["open"],
            "pending": a["pending"], "pending_reasons": dict(a["pending_reasons"]), "blocked": dict(a["blocked"]),
            "tax_sources": dict(a["tax_sources"]), "dex_fee_sources": dict(a["dex_fee_sources"]),
            "price_sources": dict(a["price_sources"]),
            "gap_median": med(gaps), "gap_p10": pct(gaps, 0.1), "gap_p90": pct(gaps, 0.9),
            "gap_book_median": med(a["gaps_book"]), "gap_book_p10": pct(a["gaps_book"], 0.1),
            "rows_gap_gt100": sum(1 for g in gaps if g is not None and g > 100),
            "rows_gap_gt200": sum(1 for g in gaps if g is not None and g > 200),
            "rows_gap_gt500": sum(1 for g in gaps if g is not None and g > 500),
            "net_median": med(a["nets"]), "net_max": max((x for x in a["nets"] if x is not None), default=None),
            "open_net_median": med(a["open_nets"]), "open_net_sum": sum(x for x in a["open_nets"] if x),
            "first_sample": min(a["samples"]), "last_sample": max(a["samples"]),
            "outlier_median": med(a["outlier"]), "symbol_outlier_median": med(a["symbol_outlier"]),
            "depth_median": med(a["depth"]), "vol_median": med(a["vol"]), "taker_bps": med(a["taker_bps"]),
            "dex_fee_bps": med(a["dex_fee_bps"]), "liq_median": med(a["liq"]),
            "withdraw_fee_usd": med(a["withdraw_fee_usd"]), "gas": med(a["gas"]),
            "feed_vs_chain_median": med(a["feed_vs_chain"]),
            "feed_vs_chain_absmax": max((abs(x) for x in a["feed_vs_chain"]), default=None),
        })
    (HERE / "routes_agg.json").write_text(json.dumps(out, indent=0), encoding="utf-8")

    fvc = feed_vs_chain
    g = {
        "rows": n,
        "taker_by_venue": {v: dict(c.most_common(8)) for v, c in taker_by_venue.items()},
        "fee_source_by_venue": {v: dict(c) for v, c in fee_source_by_venue.items()},
        "zero_taker_symbols": len(zero_taker), "zero_taker_rows": sum(zero_taker.values()),
        "dex_fee_sources": dict(dex_fee_sources), "tax_sources": dict(tax_sources),
        "pending_reasons": dict(pending_reasons), "open_by_source": dict(open_by_source),
        "feed_vs_chain": {
            "n": len(fvc), "median_abs": med([abs(x) for x in fvc]), "p90_abs": pct([abs(x) for x in fvc], 0.9),
            "share_abs_gt10": sum(1 for x in fvc if abs(x) > 10) / max(1, len(fvc)),
            "share_abs_gt25": sum(1 for x in fvc if abs(x) > 25) / max(1, len(fvc)),
            "share_abs_gt50": sum(1 for x in fvc if abs(x) > 50) / max(1, len(fvc)),
            "share_abs_gt100": sum(1 for x in fvc if abs(x) > 100) / max(1, len(fvc)),
            "by_chain": {c: {"n": len(v), "median_abs": med([abs(x) for x in v]),
                             "share_abs_gt25": sum(1 for x in v if abs(x) > 25) / max(1, len(v))}
                         for c, v in feed_vs_chain_by_chain.items()},
        },
        "quote_scale": {
            "n": len(quote_scale),
            "by_size": {str(int(s)): sum(1 for q in quote_scale if q[3] == s) for s in (100.0, 300.0, 1000.0)},
            "shortfall_gt50_at_1000": sum(1 for q in quote_scale if q[3] == 1000.0 and q[4] < 0.995),
            "shortfall_gt50_at_1000_and_100_positive": sum(
                1 for q in quote_scale if q[3] == 1000.0 and q[4] < 0.995 and (q[5] or 0) > 0),
            "shortfall_gt200_at_1000": sum(1 for q in quote_scale if q[3] == 1000.0 and q[4] < 0.98),
            "shortfall_gt200_any": sum(1 for q in quote_scale if q[4] < 0.98),
            "scale_median": med([q[4] for q in quote_scale]),
            "scale_p10": pct([q[4] for q in quote_scale], 0.1),
        },
        "book_lag_s": {"n": len(book_lag), "median": med(book_lag), "p10": pct(book_lag, 0.1),
                       "p90": pct(book_lag, 0.9), "negative": sum(1 for x in book_lag if x < -1),
                       "gt60": sum(1 for x in book_lag if x > 60),
                       "by_venue": {v: {"median": med(x), "gt60": sum(1 for y in x if y > 60), "n": len(x)}
                                    for v, x in book_lag_by_venue.items()}},
        "gas_by_chain": {c: {"median": med(v), "max": max(v)} for c, v in gas_by_chain.items()},
        "withdraw_fee_usd_by_venue_chain": {f"{v}:{c}": {"n": len(x), "median": med(x), "p90": pct(x, 0.9)}
                                            for (v, c), x in withdraw_fee_by_venue_chain.items()},
        "confirm_failed_pools": len(confirm_failed_by_pool),
        "confirm_failed_pools_never_ok_after": [
            {"pool": p, "fails": len(s), "first_fail": min(s), "last_fail": max(s),
             "ok_before": sum(1 for x in confirm_ok_by_pool.get(p, []) if x < min(s)),
             "ok_after": sum(1 for x in confirm_ok_by_pool.get(p, []) if x > min(s))}
            for p, s in confirm_failed_by_pool.items()
            if not any(x > min(s) for x in confirm_ok_by_pool.get(p, []))
        ],
    }
    (HERE / "globals.json").write_text(json.dumps(g, indent=1), encoding="utf-8")
    quote_rows = [{"route_id": q[0], "direction": q[1], "sample": q[2], "quote_size": q[3], "scale": q[4],
                   "net100": q[5], "net1000": q[6]} for q in quote_scale]
    (HERE / "quote_scales.json").write_text(json.dumps(quote_rows), encoding="utf-8")
    print(json.dumps({k: v for k, v in g.items() if k not in ("confirm_failed_pools_never_ok_after",)}, indent=1)[:6000])
    print("confirm_failed_pools_never_ok_after:", len(g["confirm_failed_pools_never_ok_after"]))


if __name__ == "__main__":
    main()
