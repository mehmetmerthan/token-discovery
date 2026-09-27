"""Run replay3 over a recording for a grid of cells, per route.

    python audit3/replay/run_replay.py --file out/taker_reality_pop_day2.jsonl \
        --out audit3/replay/results/pop_day2.json [--cells core] [--gas 0.0057] \
        [--fees audit3/replay/withdraw_fees.json] [--routes POP,...] [--phases]

``--fees`` is a JSON map {token: {"token_usd": x, "quote_usd": y,
"withdraw_s": w, "deposit_s": d}} with the venue's published withdrawal fee
of the token and of the route's quote asset on its chain, in USD, and the
assumed delays; missing tokens fall back to $1 / $1 / 900 s / 600 s.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import replay3 as R  # noqa: E402

ENGINE = R.Cell(cadence=6, latency=2.0, memory="exact", half_life=2000.0,
                strict=False, bucket=0.0, repeat_guard=True, require_followup=True,
                bridge_half_spread=0.0001)

CELLS = {
    # the engine's rules, unbounded inventory
    "engine": ENGINE,
    # the 2026-09-25 audit's key cell: no repeat guard / follow-up rule
    "a2_S": replace(ENGINE, repeat_guard=False, require_followup=False),
    "a2_P": replace(ENGINE, repeat_guard=False, require_followup=False, memory="price"),
    "a2_T": replace(ENGINE, repeat_guard=False, require_followup=False, memory="pct1"),
    "a2_none": replace(ENGINE, repeat_guard=False, require_followup=False, memory="none"),
    # the 2026-09-25 audit's sizing too: no exchange-depth cap, break-even at $300
    "a2x_S": replace(ENGINE, repeat_guard=False, require_followup=False,
                     cex_depth_cap=False, breakeven_nominal=300.0),
    "a2x_none0": replace(ENGINE, repeat_guard=False, require_followup=False,
                         cex_depth_cap=False, breakeven_nominal=300.0, memory="none",
                         half_life=0.0),
    "a2x_P0": replace(ENGINE, repeat_guard=False, require_followup=False,
                      cex_depth_cap=False, breakeven_nominal=300.0, memory="price",
                      half_life=0.0),
    "a2x_S0": replace(ENGINE, repeat_guard=False, require_followup=False,
                      cex_depth_cap=False, breakeven_nominal=300.0, half_life=0.0),
    # and their memory reading: every row, release on growth, last size only
    "a2m_P0": replace(ENGINE, repeat_guard=False, require_followup=False,
                      cex_depth_cap=False, breakeven_nominal=300.0, memory="price",
                      half_life=0.0, memory_every_row=True, a2_memory_rules=True),
    "a2m_S0": replace(ENGINE, repeat_guard=False, require_followup=False,
                      cex_depth_cap=False, breakeven_nominal=300.0, half_life=0.0,
                      memory_every_row=True, a2_memory_rules=True),
    "a2m_S": replace(ENGINE, repeat_guard=False, require_followup=False,
                     cex_depth_cap=False, breakeven_nominal=300.0,
                     memory_every_row=True, a2_memory_rules=True),
    "a2m_T": replace(ENGINE, repeat_guard=False, require_followup=False,
                     cex_depth_cap=False, breakeven_nominal=300.0, memory="pct1",
                     memory_every_row=True, a2_memory_rules=True),
    "a2_strict": replace(ENGINE, repeat_guard=False, require_followup=False, strict=True),
    # memory variants under the engine's rules
    "mem_none": replace(ENGINE, memory="none"),
    "mem_price": replace(ENGINE, memory="price"),
    "mem_pct1": replace(ENGINE, memory="pct1"),
    # own impact variants
    "imp_300": replace(ENGINE, half_life=300.0),
    "imp_inf": replace(ENGINE, half_life=float("inf")),
    "imp_0": replace(ENGINE, half_life=0.0),
    # strict fill
    "strict": replace(ENGINE, strict=True),
    # inventory
    "inv_500": replace(ENGINE, bucket=500.0),
    "inv_1000": replace(ENGINE, bucket=1000.0),
    "inv_2000": replace(ENGINE, bucket=2000.0),
    "inv_1000_strict": replace(ENGINE, bucket=1000.0, strict=True),
    # cadence and latency
    "one_second": replace(ENGINE, cadence=1),
    "lat_1": replace(ENGINE, latency=1.0),
    "lat_4": replace(ENGINE, latency=4.0),
    # the scanner's margin (10 bps) instead of the engine's 30
    "margin_10": replace(ENGINE, margin_bps=10.0),
    # the exchange leg filled on the book when the order arrives (next snapshot)
    "arrive": replace(ENGINE, arrival=0.2),
    # the shipped engine: decides on a ~2.4 s-old REST book, fills on arrival
    "rest_engine": replace(ENGINE, book_lag=2.4, arrival=0.2),
    "arrive_inv1000": replace(ENGINE, arrival=0.2, bucket=1000.0),
    # a lower fee tier: taker fees halved / quartered, fills on arrival
    "fee_half_arrive": replace(ENGINE, arrival=0.2, fee_scale=0.5),
    "fee_quarter_arrive": replace(ENGINE, arrival=0.2, fee_scale=0.25),
    # faster landing (next block on BSC is ~0.45 s; 1 s is the finest the rows allow)
    "lat_1_arrive": replace(ENGINE, arrival=0.2, latency=1.0),
    # infrastructure: a server next to KuCoin (order arrives ~20 ms after the
    # decision, from the KuCoin event log; non-KuCoin venues fall back to the
    # next 1 s snapshot, so they are only meaningful for KuCoin routes), with
    # the swap landing as today (2 s) or, with builder access, in 1 s
    "tokyo": replace(ENGINE, arrival=0.02),
    "tokyo_bundle": replace(ENGINE, arrival=0.02, latency=1.0),
    "tokyo_bundle_fee_half": replace(ENGINE, arrival=0.02, latency=1.0, fee_scale=0.5),
    # the project's live design (arbsim/live/cycle.py): swap first, then one
    # IOC limit at the decided price -/+ 25 bps, 0.3 s after the swap lands;
    # an unfilled part halts the bot and is marked at the touch
    "live_ioc": replace(ENGINE, swap_first=True),
    "live_ioc_inv1000": replace(ENGINE, swap_first=True, bucket=1000.0),
    # one $1,000 bucket set, never refilled: what inventory already in place
    # could take from a route whose transfers are closed
    "live_ioc_inv1000_norot": replace(ENGINE, swap_first=True, bucket=1000.0, rotate=False),
    # co-located: the swap lands in 1 s (builder), the hedge leaves 20 ms later
    "tokyo_live": replace(ENGINE, swap_first=True, latency=1.0, hedge_delay=0.02),
    # the pre-fix landing (the row 2 s later, even if it re-reads the same
    # Ethereum block or the same 5 s Solana aggregate): disclosure only
    "engine_stale": replace(ENGINE, fresh_pool=False),
    "live_ioc_stale": replace(ENGINE, swap_first=True, fresh_pool=False),
    # the engine's own landing times by chain (arbsim/sim/drift.py
    # DEFAULT_LATENCY_SECONDS; Solana 2 s): run_batch sets ``latency`` per route
    "live_ioc_inv1000_chainlat": replace(ENGINE, swap_first=True, bucket=1000.0),
    # capital under the live design
    "live_ioc_inv500": replace(ENGINE, swap_first=True, bucket=500.0),
    "live_ioc_inv2000": replace(ENGINE, swap_first=True, bucket=2000.0),
    # infrastructure under the live design, $1,000 per bucket: a lower fee
    # tier; co-located with builder landing; both
    "live_ioc_inv1000_fee_half": replace(ENGINE, swap_first=True, bucket=1000.0, fee_scale=0.5),
    "tokyo_live_inv1000": replace(ENGINE, swap_first=True, bucket=1000.0, latency=1.0, hedge_delay=0.02),
    "tokyo_live_inv1000_fee_half": replace(ENGINE, swap_first=True, bucket=1000.0, latency=1.0,
                                           hedge_delay=0.02, fee_scale=0.5),
}

CHAIN_LATENCY = {"bsc": 2.0, "arbitrum": 2.0, "base": 4.0, "optimism": 4.0, "avalanche": 4.0,
                 "ethereum": 15.0, "solana": 2.0}

GROUPS = {
    "core": ["engine", "a2_S", "a2_P", "a2_T", "a2_none", "a2_strict", "mem_none",
             "mem_price", "mem_pct1", "imp_300", "imp_inf", "imp_0", "strict",
             "inv_500", "inv_1000", "inv_2000", "inv_1000_strict", "one_second",
             "lat_1", "lat_4", "margin_10", "arrive", "rest_engine",
             "arrive_inv1000", "fee_half_arrive", "fee_quarter_arrive",
             "lat_1_arrive", "tokyo", "tokyo_bundle", "tokyo_bundle_fee_half",
             "live_ioc", "live_ioc_inv1000", "live_ioc_inv1000_norot", "tokyo_live",
             "engine_stale", "live_ioc_stale", "live_ioc_inv1000_chainlat",
             "live_ioc_inv500", "live_ioc_inv2000", "live_ioc_inv1000_fee_half",
             "tokyo_live_inv1000", "tokyo_live_inv1000_fee_half"],
    "quick": ["engine", "a2_S", "strict", "inv_1000"],
}


def safe_name(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in text)[:150]


def symbol_of(route_id: str) -> str:
    """The exchange token market of a route id (engine or scanner style)."""
    if "|" in route_id:
        return route_id.split("|")[-1].split("+")[0]
    parts = route_id.split(":")
    return parts[1] if len(parts) > 2 else route_id


def summarise(result: dict) -> dict:
    keep = {k: v for k, v in result.items() if k != "trade_log"}
    for k, v in list(keep.items()):
        if isinstance(v, float):
            keep[k] = round(v, 4)
    return keep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cells", default="core")
    ap.add_argument("--gas", type=float, default=None)
    ap.add_argument("--fees", default=None)
    ap.add_argument("--routes", default=None, help="comma list of tokens")
    ap.add_argument("--phases", action="store_true", help="engine cell at all 6 poll phases")
    ap.add_argument("--nominal", type=float, default=300.0)
    ap.add_argument("--trades", default=None, help="directory for per-cell trade logs")
    ap.add_argument("--start", type=float, default=None, help="unix start (inclusive)")
    ap.add_argument("--end", type=float, default=None, help="unix end (exclusive)")
    ap.add_argument("--events", default=None, help="recorder --events log for arrival fills")
    args = ap.parse_args(argv)

    t0 = time.time()
    src = Path(args.file)
    # a recorder directory (rows/<route>.jsonl, events/<symbol>.jsonl) is read
    # one route at a time; a single recording file is read whole
    files = sorted((src / "rows").glob("*.jsonl")) if src.is_dir() else [src]
    ev_dir = src / "events" if src.is_dir() else None
    events_all = R.load_events(Path(args.events)) if args.events else {}
    fees = json.loads(Path(args.fees).read_text()) if args.fees else {}
    wanted = {t.strip().upper() for t in args.routes.split(",")} if args.routes else None
    names = GROUPS.get(args.cells, args.cells.split(","))
    out = {"file": args.file, "gas": args.gas, "cells": {n: asdict(CELLS[n]) for n in names},
           "routes": {}}
    for path in files:
      data = R.load(path, nominal=args.nominal, gas_override=args.gas)
      for rid, rows in sorted(data.items()):
        token = rid.split("|")[0] if "|" in rid else rid.split(":")[1].replace("-USDT", "").replace("_USDT", "").replace("USDT", "")
        if wanted and token.upper() not in wanted:
            continue
        if args.start is not None:
            rows = [r for r in rows if r.t >= args.start]
        if args.end is not None:
            rows = [r for r in rows if r.t < args.end]
        if len(rows) < 60:
            continue
        tri = R.STRATEGY.get(rid, "") == "triangular" or "|triangular|" in rid
        events = events_all
        if ev_dir is not None:
            ev_file = ev_dir / (safe_name(symbol_of(rid)) + ".jsonl")
            events = R.load_events(ev_file) if ev_file.exists() else {}
        f = dict(fees.get(token, {}))
        if "token_units" in f:
            # published fees are in units: value them at this window's own prices
            mid0 = 0.5 * (rows[0].bids[0][0] + rows[0].asks[0][0])
            f["token_usd"] = f["token_units"] * mid0
            f["quote_usd"] = f.get("quote_units", 1.0) * (rows[0].bridge if tri else 1.0)
        route_out = {"rows": len(rows), "hours": round((rows[-1].t - rows[0].t) / 3600, 3),
                     "first": rows[0].t, "last": rows[-1].t, "cells": {}}
        for name in names:
            cell = replace(
                CELLS[name],
                withdraw_fee_token_usd=f.get("token_usd", 1.0),
                withdraw_fee_quote_usd=f.get("quote_usd", 1.0),
                withdraw_delay=f.get("withdraw_s", 900.0),
                deposit_delay=f.get("deposit_s", 600.0),
            )
            res = R.replay(rows, tri, cell, events=events.get(symbol_of(rid)))
            route_out["cells"][name] = summarise(res)
            if args.trades:
                d = Path(args.trades)
                d.mkdir(parents=True, exist_ok=True)
                with (d / f"{Path(args.file).stem}_{safe_name(rid)}_{name}.jsonl").open("w") as fh:
                    for tr in res["trade_log"]:
                        fh.write(json.dumps(tr) + "\n")
        if args.phases:
            ph = []
            for p in range(6):
                res = R.replay(rows, tri, replace(CELLS["engine"], phase=p))
                ph.append(summarise(res))
            route_out["phases"] = ph
            route_out["phase_delivered"] = {
                "mean": round(statistics.mean(x["delivered"] for x in ph), 4),
                "min": round(min(x["delivered"] for x in ph), 4),
                "max": round(max(x["delivered"] for x in ph), 4),
            }
        out["routes"][rid] = route_out
        e = route_out["cells"].get("engine") or next(iter(route_out["cells"].values()))
        print(f"{token:10} {route_out['hours']:6.2f} h  engine: {e['trades']:4d} trades "
              f"decided ${e['decided']:8.2f} delivered ${e['delivered']:8.2f} "
              f"still6 {e['still_6s']:.2f} pass {e['pass']}", flush=True)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(f"wrote {args.out} in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
