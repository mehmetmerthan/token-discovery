"""Analyse a live_record.py JSONL: block cadence, feed lag, KuCoin-move events and who restored the pool.

Usage: analyse_live.py LIVE.jsonl [HIST_SWAPS.jsonl] > report
Writes LIVE.analysis.json next to the input.
"""
import bisect
import collections
import json
import statistics
import sys

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

SYMS = ["POP", "HANA", "UB", "AKE"]


def med(xs):
    return round(statistics.median(xs), 3) if xs else None


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * q))], 3)


def main():
    path = sys.argv[1]
    hist_path = sys.argv[2] if len(sys.argv) > 2 else None
    lines = [json.loads(l) for l in open(path)]
    meta = next(l for l in lines if l["type"] == "meta")
    blocks = [l for l in lines if l["type"] == "block"]
    depth = collections.defaultdict(list)
    for l in lines:
        if l["type"] == "depth":
            depth[l["sym"]].append(l)
    bnb = [(l["t"], l["mid"]) for l in lines if l["type"] == "bnb"]
    matches = [l for l in lines if l["type"] == "match"]
    opens = {l["id"]: l for l in lines if l["type"] == "event_open"}
    closes = [l for l in lines if l["type"] == "event_close"]
    errors = [l for l in lines if l["type"] == "error"]
    final = next((l for l in lines if l["type"] == "final_stats"), None)
    out = {"file": path, "params": meta["params"], "rpcs": meta["rpcs"]}

    # ---- blocks
    if blocks:
        t0, t1 = blocks[0]["t"], blocks[-1]["t"]
        b0, b1 = blocks[0]["block"], blocks[-1]["block"]
        gaps = [blocks[i]["block"] - blocks[i - 1]["block"] for i in range(1, len(blocks))]
        dts = [blocks[i]["t"] - blocks[i - 1]["t"] for i in range(1, len(blocks))]
        out["blocks"] = {
            "first_block": b0, "last_block": b1, "span_s": round(t1 - t0, 1), "chain_blocks": b1 - b0,
            "observed_blocks": len(blocks), "block_time_s": round((t1 - t0) / (b1 - b0), 4),
            "observed_share": round(len(blocks) / (b1 - b0), 3),
            "skipped_1": sum(1 for g in gaps if g == 2), "skipped_2plus": sum(1 for g in gaps if g >= 3),
            "poll_ms_median": med([b["ms"] for b in blocks]), "poll_ms_p90": pct([b["ms"] for b in blocks], .9),
            "new_block_by_rpc": dict(collections.Counter(b["rpc"] for b in blocks)),
            "ambiguous": sum(1 for b in blocks if b["amb"]),
            "obs_interval_s_median": med(dts), "obs_interval_s_p90": pct(dts, .9),
        }
    out["final_stats"] = final
    out["errors"] = collections.Counter(e["where"] for e in errors)

    # ---- feed
    lag_d = [l["lag_ms"] for s in SYMS for l in depth[s] if l.get("lag_ms") is not None]
    lag_m = [l["lag_ms"] for l in matches]
    out["feed"] = {"depth_changes": {s: len(depth[s]) for s in SYMS},
                   "matches": dict(collections.Counter(l["sym"] for l in matches)),
                   "depth_lag_ms_median_local_minus_exchange": med(lag_d), "depth_lag_ms_p10": pct(lag_d, .1),
                   "match_lag_ms_median": med(lag_m),
                   "note": "lag = local receive clock minus exchange timestamp; the local clock is not NTP-disciplined here, so only the spread is meaningful"}

    # ---- price series for lead/lag
    def kseries(sym):
        ser = []
        bi = 0
        for l in depth[sym]:
            mid = (l["bid"] + l["ask"]) / 2
            if sym == "AKE":
                while bi + 1 < len(bnb) and bnb[bi + 1][0] <= l["t"]:
                    bi += 1
                if not bnb:
                    continue
                mid = mid / bnb[bi][1]
            ser.append((l["t"], mid))
        return ser
    K = {s: kseries(s) for s in SYMS}
    Kt = {s: [t for t, _ in K[s]] for s in SYMS}
    P = {s: [(b["t"], b["block"], b["pools"][s]["pq"]) for b in blocks if b["pools"].get(s)] for s in SYMS}
    Pt = {s: [t for t, _, _ in P[s]] for s in SYMS}

    def first_cross(series, times, t_from, ref, target_frac, direction):
        """first (t, value, idx) at/after t_from where (v/ref-1)*direction >= target_frac*|move|."""
        i = bisect.bisect_left(times, t_from)
        for j in range(i, len(series)):
            v = series[j][-1] if len(series[j]) == 3 else series[j][1]
            if (v / ref - 1.0) * direction >= target_frac:
                return j
        return None

    # ---- history swaps (window 2 covers the live window) for attribution independent of the live fetch
    H = {s: [] for s in SYMS}
    if hist_path and os.path.exists(hist_path):
        for l in open(hist_path):
            s = json.loads(l)
            s["pq_after"] = s["p_after"]
            H[s["sym"]].append(s)
        for s in SYMS:
            H[s].sort(key=lambda x: (x["block"], x["logi"]))
    Hb = {s: [x["block"] for x in H[s]] for s in SYMS}

    def hist_swaps(sym, b_from, b_to):
        i = bisect.bisect_left(Hb[sym], b_from)
        j = bisect.bisect_right(Hb[sym], b_to)
        return H[sym][i:j]

    # ---- events
    ev_rows = []
    for c in closes:
        o = opens.get(c["id"])
        if not o:
            continue
        sym = c["sym"]
        sign = 1 if c["dir"] == "up" else -1
        move = abs(o["k_move_bps"]) / 1e4
        # KuCoin: first time after t_ref the mid was >= half the move from k_ref
        jk = first_cross(K[sym], Kt[sym], o["t_ref"], o["k_ref"], move / 2, sign)
        t_k_half = K[sym][jk][0] if jk is not None else None
        # pool: first block observation after pool_ref time with >= half the move from pool_ref price
        jp = first_cross(P[sym], Pt[sym], o["pool_ref"]["t"] + 1e-6, o["pool_ref"]["pq"], move / 2, sign)
        t_p_half, b_p_half = (P[sym][jp][0], P[sym][jp][1]) if jp is not None else (None, None)
        # pool move in the 5 s before the reference (did the pool lead?)
        ip = bisect.bisect_right(Pt[sym], o["pool_ref"]["t"] - 5.0) - 1
        pre5 = None
        if ip >= 0:
            pre5 = round((o["pool_ref"]["pq"] / P[sym][ip][2] - 1.0) * sign / move, 3)
        # the swaps that did it: from the history table when it covers the range, else the live fetch
        b_lo = o["pool_ref"]["block"] + 1
        b_hi = c["block_close"] or o["pool_open"]["block"]
        src = "history"
        good = hist_swaps(sym, b_lo, b_hi) if H[sym] and Hb[sym][0] <= b_lo and Hb[sym][-1] >= b_hi else []
        if not good:
            src = "live_fetch"
            swaps = c.get("swaps") or []
            good = [s for s in swaps if "error" not in s]
        # same reference as the recorder: pool price at open, or at the reference time when the pool had already moved
        p_base = o["pool_ref"]["pq"] if o["pool_pre_frac"] >= 0.5 else o["pool_open"]["pq"]
        good = sorted(good, key=lambda s: (s["block"], s["logi"]))
        dir_swaps = [s for s in good if s.get("pq_after") and s.get("p_before") and ((s["pq_after"] / s["p_before"] - 1) * sign > 0)]
        first = good[0] if good else None
        # first swap in the move's direction landing after the open block (the first reaction to the completed move)
        first_dir_after_open = next((s for s in dir_swaps if s["block"] > o["pool_open"]["block"]), None)
        # which swap first crossed half the move in the pool
        crosser = None
        for s in good:
            if s.get("pq_after") and (s["pq_after"] / p_base - 1.0) * sign >= move / 2:
                crosser = s
                break
        row = {"id": c["id"], "sym": sym, "dir": c["dir"], "k_move_bps": o["k_move_bps"], "status": c["status"],
               "t_ref": o["t_ref"], "t_open": o["t_open"], "pool_pre_frac": o["pool_pre_frac"], "pre5_frac": pre5,
               "blocks_from_open": c["blocks"], "s_from_open": c["seconds_from_open"], "s_from_ref": c["seconds_from_ref"],
               "block_open": c["block_open"], "block_close": c["block_close"],
               "t_k_half": t_k_half, "t_p_half": t_p_half, "block_p_half": b_p_half,
               "pool_minus_kucoin_half_s": round(t_p_half - t_k_half, 3) if (t_k_half and t_p_half) else None,
               "k_now_move_bps": c.get("k_now_move_bps"), "max_frac": c.get("max_frac"),
               "n_swaps": len(good), "n_swaps_in_dir": len(dir_swaps), "swap_src": src, "swap_blocks": [b_lo, b_hi],
               "first_swap": {k: first.get(k) for k in ("block", "txi", "sender", "from", "to", "gas_price_gwei")} if first else None,
               "crosser": {k: crosser.get(k) for k in ("block", "txi", "sender", "from", "to", "gas_price_gwei")} if crosser else None,
               "first_dir_after_open": {k: first_dir_after_open.get(k) for k in ("block", "txi", "sender", "from", "to", "gas_price_gwei", "usd", "move_bps")} if first_dir_after_open else None,
               "n_swaps_in_dir_after_open": sum(1 for s in dir_swaps if s["block"] > o["pool_open"]["block"]),
               "best_at_open": o.get("best")}
        ev_rows.append(row)
    out["events"] = ev_rows

    per = {}
    for sym in SYMS:
        rows = [r for r in ev_rows if r["sym"] == sym]
        res = [r for r in rows if r["status"] == "resolved"]
        pre = [r for r in res if r["pool_pre_frac"] >= 0.5]
        post = [r for r in res if r["pool_pre_frac"] < 0.5]
        lead = [r["pool_minus_kucoin_half_s"] for r in res if r["pool_minus_kucoin_half_s"] is not None]
        crossers = [r["crosser"] for r in res if r["crosser"]]
        per[sym] = {
            "events": len(rows), "resolved": len(res), "timeouts": len(rows) - len(res),
            "k_move_bps_median": med([abs(r["k_move_bps"]) for r in rows]),
            "pool_already_half_at_open": len(pre),
            "blocks_from_open_to_half_median_when_not_pre": med([r["blocks_from_open"] for r in post]),
            "blocks_from_open_to_half_p90_when_not_pre": pct([r["blocks_from_open"] for r in post], .9),
            "s_from_open_median_when_not_pre": med([r["s_from_open"] for r in post]),
            "s_from_ref_median": med([r["s_from_ref"] for r in res]),
            "pool_minus_kucoin_half_s": {"n": len(lead), "median": med(lead), "p25": pct(lead, .25), "p75": pct(lead, .75),
                                         "pool_first": sum(1 for x in lead if x < 0), "kucoin_first": sum(1 for x in lead if x > 0)},
            "pre5_frac_median": med([r["pre5_frac"] for r in rows if r["pre5_frac"] is not None]),
            "pre5_frac_ge_half": sum(1 for r in rows if r["pre5_frac"] is not None and r["pre5_frac"] >= 0.5),
            "crosser_txi": dict(collections.Counter(c["txi"] for c in crossers)),
            "crosser_txi_le2": sum(1 for c in crossers if c["txi"] <= 2),
            "crosser_sender": [{"addr": a, "label": common.label(a) or "-", "n": n} for a, n in collections.Counter(c["sender"] for c in crossers).most_common(8)],
            "crosser_from": [{"addr": a, "n": n} for a, n in collections.Counter(c["from"] for c in crossers).most_common(8)],
            "crosser_gas_gwei_median": med([c["gas_price_gwei"] for c in crossers if c.get("gas_price_gwei") is not None]),
            "resolved_with_no_swap_found": sum(1 for r in res if r["n_swaps"] == 0),
            "distinct_crosser_senders": len({c["sender"] for c in crossers}),
            "swap_src": dict(collections.Counter(r["swap_src"] for r in rows)),
        }
        fr = [r["first_dir_after_open"] for r in rows if r["first_dir_after_open"]]
        per[sym]["first_reaction_after_open"] = {
            "n": len(fr), "events_with_none": len(rows) - len(fr),
            "blocks_after_open_median": med([r["first_dir_after_open"]["block"] - r["block_open"] for r in rows if r["first_dir_after_open"]]),
            "blocks_after_open_p90": pct([r["first_dir_after_open"]["block"] - r["block_open"] for r in rows if r["first_dir_after_open"]], .9),
            "txi": dict(collections.Counter(f["txi"] for f in fr)), "txi_le2": sum(1 for f in fr if f["txi"] <= 2),
            "txi_median": med([f["txi"] for f in fr]),
            "sender": [{"addr": a, "label": common.label(a) or "-", "n": n} for a, n in collections.Counter(f["sender"] for f in fr).most_common(8)],
            "distinct_senders": len({f["sender"] for f in fr}),
            "usd_median": med([f["usd"] for f in fr if f.get("usd") is not None]),
            "gas_gwei_median": med([f["gas_price_gwei"] for f in fr if f.get("gas_price_gwei") is not None]),
        }
    out["per_symbol"] = per

    # cross-reference with history senders
    if hist_path and os.path.exists(hist_path):
        hs = [json.loads(l) for l in open(hist_path)]
        top = {}
        for sym in SYMS:
            cnt = collections.Counter(s["sender"] for s in hs if s["sym"] == sym)
            top[sym] = cnt
        xr = {}
        for sym in SYMS:
            cr = [r["crosser"]["sender"] for r in ev_rows if r["sym"] == sym and r["crosser"]]
            xr[sym] = {"crossers_in_history_top10": sum(1 for a in cr if a in dict(top[sym].most_common(10))), "n_crossers": len(cr)}
        out["crossref_history"] = xr

    with open(path.replace(".jsonl", ".analysis.json"), "w") as f:
        json.dump(out, f, indent=1, default=str)
    print(json.dumps({k: out[k] for k in ("blocks", "feed", "per_symbol", "errors")}, indent=1, default=str))
    if "crossref_history" in out:
        print(json.dumps(out["crossref_history"]))


if __name__ == "__main__":
    main()
