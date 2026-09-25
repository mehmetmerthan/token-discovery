"""Part B of study pop-book-live: what KuCoin POP-USDT resting orders do.

Input: a recording from record_live.py / record_live2.py (depth snapshots, matches,
optionally pool polls), optionally a pool_swaps_*.jsonl from fetch_swaps.py, and the
histories JSONL.  Read only.  Prints a compact text report and writes a JSON summary.

    venv\\Scripts\\python.exe audit2/study_popbook/analyse_popbook.py --recording ... --swaps ... \
        --histories ... --label w1 --out audit2/study_popbook/summary_w1.json
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import statistics


def q(values, p):
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def r(x, n=2):
    return None if x is None else round(x, n)


def load(path):
    depth, matches, pool, meta = [], [], [], None
    reconnects = 0
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            kind = row.get("kind")
            if kind == "depth":
                d = row["data"]
                asks = [(p, s, float(p), float(s)) for p, s in d["asks"]]
                bids = [(p, s, float(p), float(s)) for p, s in d["bids"]]
                depth.append((row["recv"], d.get("timestamp"), asks, bids))
            elif kind == "match":
                m = row["data"]
                matches.append(
                    {
                        "recv": row["recv"],
                        "time": int(m["time"]) / 1e9,
                        "side": m["side"],
                        "price": m["price"],
                        "size": m["size"],
                        "pf": float(m["price"]),
                        "sf": float(m["size"]),
                        "maker": m["makerOrderId"],
                        "taker": m["takerOrderId"],
                        "tradeId": m["tradeId"],
                    }
                )
            elif kind == "pool":
                pool.append((row["recv"], row["data"]["block"], row["data"]["price"]))
            elif kind == "pool_meta":
                meta = row["data"]
            elif kind == "reconnect":
                reconnects += 1
    depth.sort(key=lambda d: d[0])
    matches.sort(key=lambda m: (m["recv"], m["tradeId"]))
    return depth, matches, pool, meta, reconnects


def oid_ts(order_id: str) -> int:
    return int(order_id[:8], 16)


class Step:
    def __init__(self, points):
        pts = sorted(points)
        self.t = [p[0] for p in pts]
        self.v = [p[1] for p in pts]

    def at(self, t):
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[i] if i >= 0 else None


def level(snapshot_side, price_str):
    for p, s, pf, sf in snapshot_side:
        if p == price_str:
            return sf
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recording", required=True)
    ap.add_argument("--swaps", default=None)
    ap.add_argument("--histories", default=None)
    ap.add_argument("--label", default="w")
    ap.add_argument("--threshold-bps", type=float, default=65.0)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    depth, matches, pool, meta, reconnects = load(args.recording)
    out = {"label": args.label, "reconnects": reconnects, "n_depth": len(depth), "n_matches": len(matches), "n_pool_polls": len(pool)}
    t0, t1 = depth[0][0], depth[-1][0]
    window = t1 - t0
    out["window"] = {"start_recv": t0, "end_recv": t1, "seconds": r(window, 1), "minutes": r(window / 60, 1)}

    # local clock vs exchange clock (depth snapshots carry KuCoin's ms timestamp)
    diffs = [ts / 1000.0 - recv for recv, ts, _, _ in depth if ts]
    offset = statistics.median(diffs) if diffs else 0.0
    mdiffs = [m["time"] - m["recv"] for m in matches]
    out["clock"] = {
        "exchange_minus_local_depth_median_s": r(offset, 3),
        "exchange_minus_local_match_median_s": r(statistics.median(mdiffs), 3) if mdiffs else None,
        "depth_push_gap_median_s": r(statistics.median([b[0] - a[0] for a, b in zip(depth, depth[1:])]), 3),
        "depth_push_gap_max_s": r(max(b[0] - a[0] for a, b in zip(depth, depth[1:])), 1),
    }

    # ---------------- pool price series on the local (recv) clock ----------------
    pool_series = None
    pool_source = None
    swaps = []
    if args.swaps:
        with open(args.swaps, "r", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if row.get("kind") == "swap":
                    swaps.append(row)
        swaps.sort(key=lambda s: (s["block"], s["logIndex"]))
    if pool:
        pts = []
        last = None
        for recv, block, price in pool:
            if price != last:
                pts.append((recv, price))
                last = price
        pool_series = Step(pts)
        pool_source = "live slot0 polls"
    elif swaps:
        # chain time -> local clock: local = chain - offset (exchange clock taken as true time)
        pts = [(s["t"] - offset, s["price_usdt_per_pop"]) for s in swaps]
        pool_series = Step(pts)
        pool_source = "Swap events (block time, shifted by the measured local-clock offset)"
    out["pool_source"] = pool_source
    out["pool_meta"] = meta
    if swaps:
        in_win = [s for s in swaps if t0 - 5 <= s["t"] - offset <= t1 + 5]
        out["swaps"] = {
            "n_in_window": len(in_win),
            "n_fetched": len(swaps),
            "first_swap_before_window_s": r(t0 - (swaps[0]["t"] - offset), 1) if swaps else None,
            "usdt_volume_in_window": r(sum(abs(s["amount0_usdt"]) for s in in_win), 2),
            "n_buy_pop": sum(1 for s in in_win if s["amount1_pop"] < 0),
            "n_sell_pop": sum(1 for s in in_win if s["amount1_pop"] > 0),
            "senders": collections.Counter(s["sender"] for s in in_win).most_common(5),
        }
        if pool and pool_series:
            # cross-check polls against swaps: price after each swap vs the next poll >= 2 s later
            errs = []
            for s in in_win:
                tl = s["t"] - offset
                p_poll = pool_series.at(tl + 2.0)
                if p_poll:
                    errs.append((p_poll / s["price_usdt_per_pop"] - 1) * 1e4)
            out["swaps"]["poll_vs_swap_price_bps_median_abs"] = r(statistics.median([abs(e) for e in errs]), 2) if errs else None
            out["swaps"]["poll_vs_swap_price_bps_max_abs"] = r(max(abs(e) for e in errs), 2) if errs else None

    # ---------------- Part 1: resting ask sizes, dwell, frequency ----------------
    active = {}  # (price_str, size_str) -> start recv
    instances = []  # (price, size, start, end, censored)
    per_size_simul = collections.defaultdict(int)
    for i, (recv, ts, asks, bids) in enumerate(depth):
        keys = set()
        counts = collections.Counter()
        for p, s, pf, sf in asks:
            keys.add((p, s))
            counts[s] += 1
        for s, c in counts.items():
            per_size_simul[s] = max(per_size_simul[s], c)
        for key in list(active):
            if key not in keys:
                instances.append((key[0], key[1], active.pop(key), recv, False))
        for key in keys:
            if key not in active:
                active[key] = recv
    for key, start in active.items():
        instances.append((key[0], key[1], start, t1, True))
    top_asks = collections.Counter()
    for recv, ts, asks, bids in depth:
        for p, s, pf, sf in asks[: args.top]:
            top_asks[s] += 1
    by_size = collections.defaultdict(lambda: {"instances": 0, "prices": set(), "dwell": [], "level_seconds": 0.0, "censored": 0})
    for p, s, start, end, censored in instances:
        d = by_size[s]
        d["instances"] += 1
        d["prices"].add(p)
        d["level_seconds"] += end - start
        if censored:
            d["censored"] += 1
        else:
            d["dwell"].append(end - start)
    size_table = []
    for s, d in by_size.items():
        size_table.append(
            {
                "size": s,
                "usd_at_mid": None,
                "instances": d["instances"],
                "distinct_prices": len(d["prices"]),
                "max_simultaneous": per_size_simul.get(s, 0),
                "level_seconds": r(d["level_seconds"], 0),
                "dwell_median_s": r(statistics.median(d["dwell"]), 1) if d["dwell"] else None,
                "dwell_p90_s": r(q(d["dwell"], 0.9), 1) if d["dwell"] else None,
                "censored": d["censored"],
                "in_top_snapshots": top_asks.get(s, 0),
            }
        )
    mid0 = (depth[0][2][0][2] + depth[0][3][0][2]) / 2
    for row in size_table:
        row["usd_at_mid"] = r(float(row["size"]) * mid0, 2)
    size_table.sort(key=lambda x: -x["level_seconds"])
    all_dwell = [e - s for _, _, s, e, c in instances if not c]
    out["part1"] = {
        "n_ask_instances_50_levels": len(instances),
        "dwell_all_median_s": r(statistics.median(all_dwell), 1),
        "dwell_all_p25_s": r(q(all_dwell, 0.25), 1),
        "dwell_all_p75_s": r(q(all_dwell, 0.75), 1),
        "share_instances_under_10s": r(sum(1 for d in all_dwell if d < 10) / len(all_dwell), 3),
        "distinct_sizes": len(by_size),
        "size_table_top": size_table[:25],
        "mid_at_start": mid0,
    }

    # ---------------- Part 3 + order ages: taker trades ----------------
    groups = collections.OrderedDict()
    for m in matches:
        groups.setdefault(m["taker"], []).append(m)
    taker_trades = []
    for taker, fills in groups.items():
        notional = sum(f["pf"] * f["sf"] for f in fills)
        taker_trades.append(
            {
                "taker": taker,
                "recv": fills[0]["recv"],
                "side": fills[0]["side"],
                "n_levels": len({f["price"] for f in fills}),
                "size": sum(f["sf"] for f in fills),
                "notional": notional,
                "taker_age_s": fills[0]["time"] - oid_ts(taker),
                "maker_ages_s": [f["time"] - oid_ts(f["maker"]) for f in fills],
                "fills": fills,
            }
        )
    per_minute = collections.Counter()
    for m in matches:
        per_minute[int((m["recv"] - t0) // 60)] += m["pf"] * m["sf"]
    minutes = int(window // 60) + 1
    pm = [per_minute.get(i, 0.0) for i in range(minutes)]
    notionals = [t["notional"] for t in taker_trades]
    match_sizes = collections.Counter(m["size"] for m in matches)
    out["part3"] = {
        "n_matches": len(matches),
        "n_taker_trades": len(taker_trades),
        "traded_usdt_total": r(sum(notionals), 2),
        "traded_usdt_per_minute_mean": r(sum(notionals) / (window / 60), 2),
        "minutes_with_no_trade": sum(1 for v in pm if v == 0),
        "per_minute_p50": r(statistics.median(pm), 2),
        "per_minute_max": r(max(pm), 2),
        "taker_trade_usd_p10_p50_p90": [r(q(notionals, 0.1), 2), r(q(notionals, 0.5), 2), r(q(notionals, 0.9), 2)],
        "taker_trade_usd_max": r(max(notionals), 2) if notionals else None,
        "buy_side_usdt": r(sum(t["notional"] for t in taker_trades if t["side"] == "buy"), 2),
        "sell_side_usdt": r(sum(t["notional"] for t in taker_trades if t["side"] == "sell"), 2),
        "match_size_top": [(s, c, r(c * float(s) * mid0, 2)) for s, c in match_sizes.most_common(8)],
        "maker_age_s_p50": r(statistics.median([a for t in taker_trades for a in t["maker_ages_s"]]), 1) if taker_trades else None,
        "taker_age_s_p50": r(statistics.median([t["taker_age_s"] for t in taker_trades]), 1) if taker_trades else None,
        "taker_trades_multilevel": sum(1 for t in taker_trades if t["n_levels"] > 1),
    }
    ten = [t for t in taker_trades if 9.7 <= t["notional"] <= 10.3]
    ten_gaps = [b["recv"] - a["recv"] for a, b in zip(ten, ten[1:])]
    out["part3"]["ten_dollar_trades"] = {
        "n": len(ten),
        "usdt": r(sum(t["notional"] for t in ten), 2),
        "share_of_turnover": r(sum(t["notional"] for t in ten) / sum(notionals), 3) if notionals else None,
        "interval_s_p50": r(statistics.median(ten_gaps), 1) if ten_gaps else None,
        "sides": dict(collections.Counter(t["side"] for t in ten)),
        "maker_age_s_p50": r(statistics.median([a for t in ten for a in t["maker_ages_s"]]), 1) if ten else None,
        "taker_age_s_p50": r(statistics.median([t["taker_age_s"] for t in ten]), 1) if ten else None,
    }
    big = sorted(taker_trades, key=lambda t: -t["notional"])[:6]
    out["part3"]["largest_taker_trades"] = [
        {"at_s": r(t["recv"] - t0, 0), "side": t["side"], "usd": r(t["notional"], 2), "levels": t["n_levels"], "maker_age_s_p50": r(statistics.median(t["maker_ages_s"]), 0)}
        for t in big
    ]
    # the recurring ~5,4xx pair (the same size traded back and forth)
    recurring = [t for t in taker_trades if 5300 <= t["size"] <= 5600 and t["n_levels"] == 1]
    gaps = [b["recv"] - a["recv"] for a, b in zip(recurring, recurring[1:])]
    out["part3"]["recurring_5400_pair"] = {
        "n": len(recurring),
        "usdt": r(sum(t["notional"] for t in recurring), 2),
        "share_of_turnover": r(sum(t["notional"] for t in recurring) / sum(notionals), 3) if notionals else None,
        "interval_s_p50": r(statistics.median(gaps), 1) if gaps else None,
        "sides": collections.Counter(t["side"] for t in recurring),
        "maker_age_s_p50": r(statistics.median([a for t in recurring for a in t["maker_ages_s"]]), 1) if recurring else None,
    }

    # ---------------- Part 2: what happens to a level that gets hit ----------------
    depth_t = [d[0] for d in depth]
    events2 = []
    for t in taker_trades:
        side_idx = 2 if t["side"] == "buy" else 3  # buy taker hits asks
        i_before = bisect.bisect_left(depth_t, t["recv"] - 0.02) - 1
        if i_before < 0:
            continue
        before = depth[i_before]
        by_price = collections.defaultdict(float)
        for f in t["fills"]:
            by_price[f["price"]] += f["sf"]
        for price, traded in by_price.items():
            size_before = level(before[side_idx], price)
            j = i_before
            while size_before is None and j > max(0, i_before - 5):
                j -= 1
                size_before = level(depth[j][side_idx], price)
            i_after = bisect.bisect_right(depth_t, t["recv"])
            rec = {"t": t["recv"], "side": t["side"], "price": price, "traded": traded, "size_before": size_before, "after": {}}
            for tag, dt in (("next", 0.0), ("1s", 1.0), ("5s", 5.0), ("30s", 30.0)):
                k = bisect.bisect_right(depth_t, t["recv"] + dt) - 1 if dt else i_after
                if k >= len(depth) or k < 0:
                    rec["after"][tag] = None
                    continue
                rec["after"][tag] = level(depth[k][side_idx], price)
            nxt = rec["after"]["next"]
            if size_before is None:
                cls = "level_not_in_book_before"
            elif nxt is None:
                cls = "gone"
            elif abs((size_before - traded) - nxt) <= 1.0:
                cls = "shrunk_by_traded"
            elif nxt >= size_before - 1.0:
                cls = "unchanged_or_grew"
            else:
                cls = "shrunk_other"
            rec["class"] = cls
            # re-post: a (price, size) pair with the same size as before (or the traded size) that was NOT
            # in the book before the hit and appears on the same side within 60 s
            repost = None
            look_sizes = {before_s for before_s in [f"{int(size_before)}" if size_before else None] if before_s}
            look_sizes |= {f["size"] for f in t["fills"] if f["price"] == price}
            present_before = {(p, s) for p, s, pf, sf in before[side_idx]}
            for k in range(i_after, len(depth)):
                if depth[k][0] - t["recv"] > 60:
                    break
                for p, s, pf, sf in depth[k][side_idx]:
                    if s in look_sizes and p != price and (p, s) not in present_before:
                        repost = {"after_s": r(depth[k][0] - t["recv"], 1), "price": p, "size": s, "bps_from_hit": r((pf / float(price) - 1) * 1e4, 0)}
                        break
                if repost:
                    break
            rec["repost"] = repost
            events2.append(rec)
    cls_counter = collections.Counter(e["class"] for e in events2)
    reposts = [e["repost"]["after_s"] for e in events2 if e["repost"]]
    out["part2"] = {
        "n_hit_levels": len(events2),
        "classes_at_next_snapshot": dict(cls_counter),
        "gone_by_1s": sum(1 for e in events2 if e["after"]["1s"] is None),
        "gone_by_5s": sum(1 for e in events2 if e["after"]["5s"] is None),
        "gone_by_30s": sum(1 for e in events2 if e["after"]["30s"] is None),
        "same_size_reappears_within_60s": len(reposts),
        "repost_delay_s_p50": r(statistics.median(reposts), 1) if reposts else None,
        "examples": events2[:6],
    }

    # ---------------- Part 4: the trade condition ----------------
    thr_mult = 1 - args.threshold_bps / 1e4
    part4 = {"threshold_bps": args.threshold_bps, "pool_source": pool_source}
    if pool_series is not None:
        # event times: every depth snapshot and every pool change
        ev = sorted(set(depth_t) | {t for t in pool_series.t if t0 <= t <= t1})
        qual_seconds = 0.0
        known_seconds = 0.0
        qual_notional_time = 0.0
        inst = {}  # price_str -> dict
        finished = []
        gap_samples = []
        segs_with_qual = 0
        buy_matches = [m for m in matches if m["side"] == "buy"]
        buy_t = [m["recv"] for m in buy_matches]

        def matched_at(price, a, b):
            lo = bisect.bisect_left(buy_t, a)
            hi = bisect.bisect_right(buy_t, b)
            return sum(m["sf"] for m in buy_matches[lo:hi] if m["price"] == price)

        prev_t = None
        bins = collections.defaultdict(lambda: {"sec": 0.0, "gap": 0.0, "qual_sec": 0.0, "qual_usd": 0.0, "pool": 0.0, "ask": 0.0})
        for n, t in enumerate(ev):
            t_next = ev[n + 1] if n + 1 < len(ev) else t1
            dur = max(0.0, t_next - t)
            i = bisect.bisect_right(depth_t, t) - 1
            asks = depth[i][2]
            bids = depth[i][3]
            P = pool_series.at(t)
            if P is None or not asks:
                prev_t = t
                continue
            known_seconds += dur
            thr = P * thr_mult
            gap_bps = ((P / asks[0][2]) - 1) * 1e4
            gap_samples.append(gap_bps * (dur if dur > 0 else 0))
            qual = [(p, s, pf, sf) for p, s, pf, sf in asks if pf <= thr]
            book_prices = {p: sf for p, s, pf, sf in asks}
            b = bins[int((t - t0) // 300)]
            b["sec"] += dur
            b["gap"] += gap_bps * dur
            b["pool"] += P * dur
            b["ask"] += asks[0][2] * dur
            if qual:
                qual_seconds += dur
                segs_with_qual += 1
                qual_usd = sum(pf * sf for _, _, pf, sf in qual)
                qual_notional_time += qual_usd * dur
                b["qual_sec"] += dur
                b["qual_usd"] += qual_usd * dur
            qual_prices = {p for p, _, _, _ in qual}
            for p, s, pf, sf in qual:
                if p not in inst:
                    inst[p] = {"price": p, "start": t, "size_start": sf, "size_min": sf, "size_last": sf, "edge_max_bps": 0.0, "taken": 0.0, "partial_takes": 0}
                d = inst[p]
                if sf < d["size_last"]:
                    took = matched_at(p, (prev_t if prev_t is not None else t) - 0.5, t + 0.5)
                    if took > 0:
                        d["taken"] += min(took, d["size_last"] - sf)
                        d["partial_takes"] += 1
                d["size_last"] = sf
                d["size_min"] = min(d["size_min"], sf)
                d["edge_max_bps"] = max(d["edge_max_bps"], (P / pf - 1) * 1e4)
            for p in list(inst):
                if p in qual_prices:
                    continue
                d = inst.pop(p)
                d["end"] = t
                d["stood_s"] = t - d["start"]
                if p not in book_prices:
                    took = matched_at(p, (prev_t if prev_t is not None else t) - 0.5, t + 0.5)
                    if took >= d["size_last"] - 1.0:
                        d["outcome"] = "taken_by_taker"
                        d["taken"] += d["size_last"]
                    elif took > 0:
                        d["outcome"] = "partly_taken_then_gone"
                        d["taken"] += took
                    else:
                        # moved? same size reappears on the ask side within 10 s at another price
                        moved = None
                        size_str = f"{int(d['size_last'])}"
                        for k in range(i, len(depth)):
                            if depth[k][0] - t > 10:
                                break
                            for p2, s2, pf2, sf2 in depth[k][2]:
                                if s2 == size_str and p2 != p:
                                    moved = (r(depth[k][0] - t, 1), p2, r((pf2 / float(p) - 1) * 1e4, 0))
                                    break
                            if moved:
                                break
                        d["outcome"] = "moved_same_size" if moved else "cancelled_no_match"
                        d["moved_to"] = moved
                else:
                    d["outcome"] = "pool_fell_below_threshold"
                finished.append(d)
            prev_t = t
        for p, d in inst.items():
            d["end"] = t1
            d["stood_s"] = t1 - d["start"]
            d["outcome"] = "censored_at_window_end"
            finished.append(d)
        outcomes = collections.Counter(d["outcome"] for d in finished)
        stood = [d["stood_s"] for d in finished]
        # chain instances that are the same order re-quoted (same size, next price, within 2 s)
        finished.sort(key=lambda d: d["start"])
        by_price = collections.defaultdict(list)
        for d in finished:
            by_price[d["price"]].append(d)
        nxt_of = {}
        linked = set()
        for a in finished:
            if a["outcome"] != "moved_same_size" or not a.get("moved_to"):
                continue
            for b in by_price[a["moved_to"][1]]:
                if id(b) in linked or b is a:
                    continue
                if abs(b["size_start"] - a["size_last"]) < 1.0 and -0.05 <= b["start"] - a["end"] <= 2.0:
                    nxt_of[id(a)] = b
                    linked.add(id(b))
                    break
        chains = []
        for a in finished:
            if id(a) in linked:
                continue
            members = [a]
            while id(members[-1]) in nxt_of:
                members.append(nxt_of[id(members[-1])])
            first, last = members[0], members[-1]
            chains.append(
                {
                    "size": int(first["size_start"]),
                    "usd": r(first["size_start"] * float(first["price"]), 2),
                    "moves": len(members) - 1,
                    "stood_s": r(sum(m["stood_s"] for m in members), 1),
                    "outcome": last["outcome"],
                    "taken_usd": r(sum(m["taken"] for m in members) * float(last["price"]), 2),
                    "drift_bps": r((float(last["price"]) / float(first["price"]) - 1) * 1e4, 0),
                    "first_price": first["price"],
                    "start_s": r(first["start"] - t0, 0),
                }
            )
        chain_outcomes = collections.Counter(c["outcome"] for c in chains)
        part4["orders_after_chaining"] = {
            "n_orders": len(chains),
            "n_instances": len(finished),
            "orders_usd_each_once": r(sum(c["usd"] for c in chains), 2),
            "orders_usd_taken_by_other_takers": r(sum(c["taken_usd"] for c in chains), 2),
            "outcomes": dict(chain_outcomes),
            "stood_s_p50": r(statistics.median([c["stood_s"] for c in chains]), 1) if chains else None,
            "stood_s_p90": r(q([c["stood_s"] for c in chains], 0.9), 1) if chains else None,
            "orders_with_3plus_moves": sum(1 for c in chains if c["moves"] >= 3),
            "walking_orders_usd": r(sum(c["usd"] for c in chains if c["moves"] >= 3), 2),
            "size_counter": collections.Counter(c["size"] for c in chains).most_common(8),
            "usd_p50": r(statistics.median([c["usd"] for c in chains]), 2) if chains else None,
            "usd_max": r(max(c["usd"] for c in chains), 2) if chains else None,
            "orders_over_50usd": sum(1 for c in chains if c["usd"] >= 50),
            "orders_over_50usd_usd": r(sum(c["usd"] for c in chains if c["usd"] >= 50), 2),
            "orders_over_50usd_outcomes": dict(collections.Counter(c["outcome"] for c in chains if c["usd"] >= 50)),
            "orders_over_50usd_stood_s": [c["stood_s"] for c in chains if c["usd"] >= 50][:20],
            "largest": sorted(chains, key=lambda c: -c["usd"])[:8],
        }
        taken_usd = sum(d["taken"] * float(d["price"]) for d in finished)
        instance_usd = sum(d["size_start"] * float(d["price"]) for d in finished)
        part4["per_5min"] = [
            {
                "from_min": k * 5,
                "pool_mean": r(b["pool"] / b["sec"], 6) if b["sec"] else None,
                "best_ask_mean": r(b["ask"] / b["sec"], 6) if b["sec"] else None,
                "gap_pool_over_ask_bps": r(b["gap"] / b["sec"], 0) if b["sec"] else None,
                "share_condition_holds": r(b["qual_sec"] / b["sec"], 2) if b["sec"] else None,
                "mean_qual_usd_when_holds": r(b["qual_usd"] / b["qual_sec"], 1) if b["qual_sec"] else 0.0,
            }
            for k, b in sorted(bins.items())
        ]
        part4.update(
            {
                "known_seconds": r(known_seconds, 0),
                "seconds_with_qualifying_ask": r(qual_seconds, 0),
                "share_of_time_condition_holds": r(qual_seconds / known_seconds, 3) if known_seconds else None,
                "mean_qualifying_notional_usd_when_holds": r(qual_notional_time / qual_seconds, 2) if qual_seconds else None,
                "time_weighted_mean_gap_pool_over_best_ask_bps": r(sum(gap_samples) / known_seconds, 1) if known_seconds else None,
                "n_qualifying_ask_instances": len(finished),
                "stood_s_p50": r(statistics.median(stood), 1) if stood else None,
                "stood_s_p90": r(q(stood, 0.9), 1) if stood else None,
                "stood_s_max": r(max(stood), 1) if stood else None,
                "outcomes": dict(outcomes),
                "instance_notional_usd_sum_each_once": r(instance_usd, 2),
                "usd_of_qualifying_asks_taken_by_other_takers": r(taken_usd, 2),
                "distinct_sizes_among_instances": collections.Counter(f"{int(d['size_start'])}" for d in finished).most_common(8),
                "edge_max_bps_p50": r(statistics.median([d["edge_max_bps"] for d in finished]), 1) if finished else None,
                "examples": [
                    {k: (r(v, 1) if isinstance(v, float) else v) for k, v in d.items() if k in ("price", "size_start", "stood_s", "outcome", "edge_max_bps", "taken", "moved_to")}
                    for d in finished[:8]
                ],
            }
        )
        # were the asks that other takers hit qualifying at the time?
        hit_q = 0
        hit_n = 0
        hit_q_usd = {"ten_dollar_taker": 0.0, "other_taker": 0.0}
        hit_q_n = {"ten_dollar_taker": 0, "other_taker": 0}
        exact_size_matches = 0
        for t in taker_trades:
            if t["side"] != "buy":
                continue
            P = pool_series.at(t["recv"])
            if P is None:
                continue
            cls = "ten_dollar_taker" if 9.7 <= t["notional"] <= 10.3 else "other_taker"
            for f in t["fills"]:
                hit_n += 1
                if f["pf"] <= P * thr_mult:
                    hit_q += 1
                    hit_q_usd[cls] += f["pf"] * f["sf"]
                    hit_q_n[cls] += 1
        part4["buy_fills_by_others"] = hit_n
        part4["buy_fills_by_others_at_qualifying_price"] = hit_q
        part4["qualifying_fills_usd_by_taker_class"] = {k: r(v, 2) for k, v in hit_q_usd.items()}
        part4["qualifying_fills_n_by_taker_class"] = hit_q_n
        # the same on the bid side for symmetry: bids above pool*(1+thr) (sell KuCoin, buy pool)
        bid_q_seconds = 0.0
        for n, t in enumerate(ev):
            t_next = ev[n + 1] if n + 1 < len(ev) else t1
            i = bisect.bisect_right(depth_t, t) - 1
            P = pool_series.at(t)
            if P is None or not depth[i][3]:
                continue
            if depth[i][3][0][2] >= P * (1 + args.threshold_bps / 1e4):
                bid_q_seconds += t_next - t
        part4["seconds_with_bid_above_pool_plus_threshold"] = r(bid_q_seconds, 0)
    out["part4"] = part4

    # ---------------- Part 5: match feed vs histories ----------------
    if args.histories:
        hist = {}
        fetches = []
        with open(args.histories, "r", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                rows = (row.get("payload") or {}).get("data") or []
                fetches.append((row["recv"], len(rows), min(int(x["time"]) / 1e9 for x in rows) if rows else None))
                for x in rows:
                    hist[x["tradeId"]] = x
        feed_ids = {m["tradeId"]: m for m in matches}
        if fetches:
            last_fetch = max(f[0] for f in fetches)
            earliest_covered = min(f[2] for f in fetches if f[2])
            feed_in_range = {k: m for k, m in feed_ids.items() if m["time"] <= last_fetch + offset - 1.0}
            hist_in_range = {k: x for k, x in hist.items() if matches and int(x["time"]) / 1e9 >= matches[0]["time"]}
            missing_from_hist = [k for k in feed_in_range if k not in hist]
            missing_from_feed = [k for k in hist_in_range if k not in feed_ids]
            mismatched = [k for k in feed_in_range if k in hist and (hist[k]["price"] != feed_in_range[k]["price"] or hist[k]["size"] != feed_in_range[k]["size"] or hist[k]["side"] != feed_in_range[k]["side"])]
            out["part5"] = {
                "fetches": len(fetches),
                "rows_per_fetch": [f[1] for f in fetches],
                "histories_earliest_trade_covered_local": earliest_covered - offset if earliest_covered else None,
                "feed_trades_in_range": len(feed_in_range),
                "histories_trades_in_range": len(hist_in_range),
                "in_feed_not_in_histories": len(missing_from_hist),
                "in_histories_not_in_feed": len(missing_from_feed),
                "price_size_side_mismatches": len(mismatched),
                "histories_100_rows_span_minutes": r((max(int(x["time"]) for x in hist.values()) - min(int(x["time"]) for x in hist.values())) / 6e10, 1) if hist else None,
            }

    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(out, handle, indent=1, default=str)

    # ---------------- compact text report ----------------
    p = print
    p(f"== {args.label}: {out['window']['minutes']} min, {len(depth)} depth snapshots, {len(matches)} matches, {len(pool)} pool polls, reconnects {reconnects}")
    p(f"clock: exchange-local {out['clock']}")
    if "swaps" in out:
        p(f"swaps: {out['swaps']}")
    p(f"pool source: {pool_source}")
    p1 = out["part1"]
    p(f"\n-- Part 1: {p1['n_ask_instances_50_levels']} (price,size) ask instances over 50 levels; dwell median {p1['dwell_all_median_s']} s (p25 {p1['dwell_all_p25_s']}, p75 {p1['dwell_all_p75_s']}); {p1['share_instances_under_10s']:.0%} under 10 s; {p1['distinct_sizes']} distinct sizes")
    p("size      $@mid   inst  prices  simul  lvl-sec  dwell50  dwell90  top20-snaps")
    for row in p1["size_table_top"][:18]:
        p(f"{row['size']:>8} {row['usd_at_mid']:>7} {row['instances']:>6} {row['distinct_prices']:>7} {row['max_simultaneous']:>6} {row['level_seconds']:>8} {str(row['dwell_median_s']):>8} {str(row['dwell_p90_s']):>8} {row['in_top_snapshots']:>8}")
    p3 = out["part3"]
    p(f"\n-- Part 3: {p3['n_matches']} matches in {p3['n_taker_trades']} taker trades; ${p3['traded_usdt_total']} traded, ${p3['traded_usdt_per_minute_mean']}/min mean, median minute ${p3['per_minute_p50']}, max minute ${p3['per_minute_max']}, {p3['minutes_with_no_trade']} minutes empty")
    p(f"   taker trade $ p10/p50/p90 {p3['taker_trade_usd_p10_p50_p90']}, max ${p3['taker_trade_usd_max']}; buy ${p3['buy_side_usdt']} sell ${p3['sell_side_usdt']}; multi-level {p3['taker_trades_multilevel']}")
    p(f"   match sizes (size, n, $): {p3['match_size_top']}")
    p(f"   maker age at fill p50 {p3['maker_age_s_p50']} s; taker order age p50 {p3['taker_age_s_p50']} s")
    p(f"   recurring ~5,4xx pair: {p3['recurring_5400_pair']}")
    p(f"   $10-notional trades: {p3['ten_dollar_trades']}")
    p(f"   largest taker trades: {p3['largest_taker_trades']}")
    p2 = out["part2"]
    p(f"\n-- Part 2: {p2['n_hit_levels']} hit levels: at next snapshot {p2['classes_at_next_snapshot']}; gone by 1 s {p2['gone_by_1s']}, 5 s {p2['gone_by_5s']}, 30 s {p2['gone_by_30s']}; same size reappears elsewhere within 60 s: {p2['same_size_reappears_within_60s']} (delay p50 {p2['repost_delay_s_p50']} s)")
    p4 = out["part4"]
    p(f"\n-- Part 4 (ask <= pool x (1 - {args.threshold_bps} bps)):")
    for k, v in p4.items():
        if k not in ("per_5min", "examples"):
            p(f"   {k}: {v}")
    if "per_5min" in p4:
        p("   from_min  pool_mean  best_ask_mean  gap_bps  share_holds  mean_qual_usd")
        for b in p4["per_5min"]:
            p(f"   {b['from_min']:>8} {str(b['pool_mean']):>10} {str(b['best_ask_mean']):>14} {str(b['gap_pool_over_ask_bps']):>8} {str(b['share_condition_holds']):>11} {str(b['mean_qual_usd_when_holds']):>13}")
    if "examples" in p4:
        p(f"   examples: {p4['examples']}")
    if "part5" in out:
        p(f"\n-- Part 5: {out['part5']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
