"""Is the recorder internally consistent?  Streams a taker_reality file and
re-derives, per row: breakeven_bps from the stored fee parts, spread_bps,
the side flag from the stored top of book, the crossing notional over the
10 stored levels, and the consumed list.  Prints mismatch counts.

    python audit2/review/analysers/check_recorder.py out/taker_reality_pop_day2.jsonl
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict

NOMINAL = 300.0


def walk_asks(levels, budget):
    spent = 0.0
    out = []
    for price, size in levels:
        cap = price * size
        rem = budget - spent
        if rem <= cap:
            out.append((price, rem / price))
            return out, spent + rem, False
        out.append((price, size))
        spent += cap
    return out, spent, True


def walk_bids(levels, qty):
    filled = 0.0
    out = []
    for price, size in levels:
        rem = qty - filled
        if rem <= size:
            out.append((price, rem))
            return out, filled + rem, False
        out.append((price, size))
        filled += size
    return out, filled, True


def main(path: str) -> None:
    stats = defaultdict(Counter)
    worst_be = defaultdict(float)
    crossing_trunc = defaultdict(lambda: [0, 0.0, 0.0])  # rows where 10-level sum < recorded crossing
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            route = r.get("token", r["route"][:8])
            c = stats[route]
            c["rows"] += 1
            tri = r["strategy"] == "triangular"
            kcs = r.get("kcs_discount", 0.0)
            parts = (
                r["cex_taker_fee_bps"] * (1 - kcs)
                + (r["bridge_taker_fee_bps"] * (1 - kcs) if tri else 0.0)
                + r["dex_fee_bps"]
                + r["dex_slip_bps"]
                + (r.get("cex_slip_bps", 0.0) if tri else 0.0)
                + r["gas_usd"] / NOMINAL * 1e4
            )
            resid = r["breakeven_bps"] - parts
            worst_be[route] = max(worst_be[route], abs(resid))
            if abs(resid) > 0.05:
                c["breakeven_mismatch"] += 1
            spread = max(20.0, min(1000.0, r["breakeven_bps"] + 30.0))
            if abs(spread - r["spread_bps"]) > 0.01:
                c["spread_mismatch"] += 1
            ref = r["reference"]
            bids, asks = r["bids"], r["asks"]
            if not bids or not asks:
                c["empty_book"] += 1
                continue
            bid_px = ref * (1 - spread / 1e4)
            ask_px = ref * (1 + spread / 1e4)
            side = "bid" if asks[0][0] <= bid_px else ("ask" if bids[0][0] >= ask_px else "")
            if side != r["side"]:
                c["side_mismatch"] += 1
            edge = max((bids[0][0] / ref - 1) * 1e4, (1 - asks[0][0] / ref) * 1e4)
            if abs(edge - r["edge_bps"]) > 0.01:
                c["edge_mismatch"] += 1
            if not side:
                continue
            c["side_" + side] += 1
            if side == "bid":
                lv = [l for l in asks if l[0] <= bid_px]
            else:
                lv = [l for l in bids if l[0] >= ask_px]
            cross10 = sum(p * s for p, s in lv)
            rec_cross = r["crossing_usd"]
            if rec_cross > cross10 + 0.01:
                t = crossing_trunc[route]
                t[0] += 1
                t[1] += rec_cross - cross10
                t[2] = max(t[2], rec_cross - cross10)
                if min(NOMINAL, rec_cross) > cross10 + 0.01:
                    c["fill_beyond_10_levels"] += 1
            fill = r["fill_usd"]
            if abs(fill - min(NOMINAL, rec_cross)) > 0.01:
                c["fill_mismatch"] += 1
            # consumed re-walk over the stored levels
            if side == "bid":
                cons, _, exhausted = walk_asks(asks, fill)
            else:
                cons, _, exhausted = walk_bids(bids, fill / ref)
            rec = [tuple(x) for x in r["consumed"]]
            if exhausted:
                c["consumed_exhausts_10_levels"] += 1
            elif len(rec) != len(cons) or any(
                abs(a[0] - b[0]) > 1e-12 or abs(a[1] - b[1]) > 1e-6 * max(1.0, abs(b[1])) for a, b in zip(rec, cons)
            ):
                c["consumed_mismatch"] += 1
    for route in sorted(stats):
        c = stats[route]
        t = crossing_trunc[route]
        print(f"{route:9} rows {c['rows']:>7}  bid {c['side_bid']:>6}  ask {c['side_ask']:>5}  "
              f"breakeven mismatches {c['breakeven_mismatch']} (worst {worst_be[route]:.4f} bps)  "
              f"spread {c['spread_mismatch']}  side {c['side_mismatch']}  edge {c['edge_mismatch']}  "
              f"fill {c['fill_mismatch']}  consumed {c['consumed_mismatch']}  "
              f"consumed-exhausts-10 {c['consumed_exhausts_10_levels']}")
        print(f"          crossing beyond the 10 stored levels: {t[0]} rows, mean +${t[1] / max(1, t[0]):.2f}, "
              f"max +${t[2]:.2f}; rows where the $300-capped fill needed more than 10 levels: {c['fill_beyond_10_levels']}")


if __name__ == "__main__":
    main(sys.argv[1])
