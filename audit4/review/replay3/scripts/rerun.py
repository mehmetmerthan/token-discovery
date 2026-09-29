"""Re-run audit3's verdict cell (live_ioc_inv1000) and variants on a few
routes of a recording, set up exactly as audit3/replay/run_batch.py does
(fees, taxes, Jupiter per-mint excess, KuCoin event log), with the original
replay3 and with this review's patched copy.

    venv/Scripts/python.exe audit4/review/replay3/scripts/rerun.py \
        --rec audit3/recordings/b1 --routes id1,id2 --out audit4/review/replay3/results/x.json \
        [--variants orig,same,quotefee,revert50,mid,norepeat,cad1,hl300,hl0,fair] [--workers 3]

Reads the recording read-only; writes only --out.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVIEW = HERE.parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
sys.path.insert(0, str(REVIEW))

import replay3 as R  # noqa: E402  (audit3's, read-only)
import replay3_patched as P  # noqa: E402
import run_batch as B  # noqa: E402
from run_replay import CELLS, CHAIN_LATENCY, safe_name, symbol_of  # noqa: E402

BRIDGE_CHAIN = {"bsc": ("bsc", "bep20"), "ethereum": ("eth", "erc20"), "base": ("base",),
                "arbitrum": ("arbitrum",), "avalanche": ("avaxc",), "optimism": ("optimism",)}

# variant name -> (module, base cell, overrides, fix the triangular quote fee?)
VARIANTS = {
    "orig": ("R", "live_ioc_inv1000", {}, False),
    "same": ("P", "live_ioc_inv1000", {}, False),
    "quotefee": ("P", "live_ioc_inv1000", {}, True),
    "revert50": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0}, False),
    "mid": ("P", "live_ioc_inv1000", {"halt_mark": "mid"}, False),
    "norepeat": ("P", "live_ioc_inv1000", {"repeat_guard": False}, False),
    "nofollow": ("P", "live_ioc_inv1000", {"require_followup": False}, False),
    "cad1": ("P", "live_ioc_inv1000", {"cadence": 1}, False),
    "hl300": ("P", "live_ioc_inv1000", {"half_life": 300.0}, False),
    "hl0": ("P", "live_ioc_inv1000", {"half_life": 0.0}, False),
    "margin10": ("P", "live_ioc_inv1000", {"margin_bps": 10.0}, False),
    "fair": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "mid"}, True),
    "fair_hl300": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "mid",
                                             "half_life": 300.0}, True),
    "fair_all": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "mid",
                                           "half_life": 300.0, "repeat_guard": False,
                                           "cadence": 1}, True),
    "solhedge": ("P", "live_ioc_inv1000", {"hedge_nominal": True}, False),
    "memrel": ("P", "live_ioc_inv1000", {"memory": "price", "a2_memory_rules": True}, False),
    "fair2": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "mid",
                                        "hedge_nominal": True}, True),
    "fair2_all": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "mid",
                                            "hedge_nominal": True, "half_life": 300.0,
                                            "repeat_guard": False, "cadence": 1}, True),
    "touch": ("P", "live_ioc_inv1000", {"halt_mark": "touch"}, False),
    "fair_touch": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "touch",
                                             "hedge_nominal": True}, True),
    "fair_touch_all": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "touch",
                                                 "hedge_nominal": True, "half_life": 300.0,
                                                 "repeat_guard": False, "cadence": 1}, True),
    "engine_orig": ("R", "engine", {}, False),
    "live_unbounded": ("R", "live_ioc", {}, False),
}


def bridge_fee_units(spec: dict, cur: dict) -> float | None:
    """KuCoin's published withdrawal fee of the bridge coin on the route's
    chain, in bridge units (used as a proxy for every venue)."""
    b = (spec.get("bridge_symbol") or "").upper()
    for sep in ("-USDT", "_USDT", "USDT"):
        if b.endswith(sep):
            b = b[: -len(sep)]
            break
    if not b:
        return None
    for ch in (cur.get(b) or {}).get("chains") or []:
        if (ch.get("chainId") or "").lower() in BRIDGE_CHAIN.get(spec["chain"], ()):
            return float(ch.get("withdrawalMinFee") or 0.0)
    return None


def work(job):
    rid, recs, spec, variants = job
    t0 = time.time()
    rows = []
    for rec in recs:
        f = Path(rec) / "rows" / f"{safe_name(rid)}.jsonl"
        if f.exists():
            rows.extend(R.load(f).get(rid, []))
    rows.sort(key=lambda r: r.t)
    P.STRATEGY.update(R.STRATEGY)
    if len(rows) < 60:
        return rid, {"error": "few rows"}
    tri = R.STRATEGY.get(rid) == "triangular" or "|triangular|" in rid
    events = None
    if spec["venue"] == "kucoin":
        ev = ([], [], [])
        for rec in recs:
            f = Path(rec) / "events" / f"{safe_name(spec['symbol'])}.jsonl"
            if f.exists():
                for sym, (ts, bs, as_) in R.load_events(f).items():
                    if sym == symbol_of(rid):
                        ev[0].extend(ts)
                        ev[1].extend(bs)
                        ev[2].extend(as_)
        if ev[0]:
            order = sorted(range(len(ev[0])), key=ev[0].__getitem__)
            events = tuple([x[i] for i in order] for x in ev)
    f = dict(spec.get("_fees") or {})
    mid0 = 0.5 * (rows[0].bids[0][0] + rows[0].asks[0][0])
    tok_usd = f.get("token_usd", f.get("token_units", 0.0) * mid0 if "token_units" in f else 1.0)
    quote_usd = f.get("quote_units", 1.0) * (rows[0].bridge if tri else 1.0)
    fixed_quote_usd = quote_usd
    if tri and spec.get("_bridge_units") is not None:
        fixed_quote_usd = spec["_bridge_units"] * rows[0].bridge
    elif tri:
        fixed_quote_usd = 1.0
    tax = spec.get("_tax")
    xb, xs = (spec.get("_dex_extra") or (0.0, 0.0))
    out = {"venue": spec["venue"], "chain": spec["chain"], "tri": tri, "rows": len(rows),
           "hours": round((rows[-1].t - rows[0].t) / 3600, 3), "quote_fee_usd_batch": quote_usd,
           "quote_fee_usd_fixed": fixed_quote_usd, "token_fee_usd": tok_usd, "v": {}}
    for name in variants:
        mod, base, over, fix = VARIANTS[name]
        c0 = replace(CELLS[base], withdraw_fee_token_usd=tok_usd,
                     withdraw_fee_quote_usd=fixed_quote_usd if fix else quote_usd,
                     withdraw_delay=f.get("withdraw_s", 900.0), deposit_delay=f.get("deposit_s", 600.0),
                     tax_buy=tax["tax_buy"] + xb / 1e4, tax_sell=tax["tax_sell"] + xs / 1e4)
        if mod == "R":
            res = R.replay(rows, tri, replace(c0, **over), events=events)
        else:
            res = P.replay(rows, tri, P.Cell(**{**asdict(c0), **over}), events=events)
        keep = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in res.items() if k != "trade_log"}
        out["v"][name] = keep
    out["seconds"] = round(time.time() - t0, 1)
    return rid, out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", required=True)
    ap.add_argument("--routes", required=True, help="comma list or @file")
    ap.add_argument("--out", required=True)
    ap.add_argument("--variants", default="orig,same,quotefee,revert50,mid,norepeat,cad1,hl300,fair")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--excess", default=None, help="per-route Jupiter excess JSON {route: [buy, sell, ...]}")
    args = ap.parse_args(argv)
    recs = args.rec.split(",")
    routes = (Path(args.routes[1:]).read_text().split() if args.routes.startswith("@")
              else args.routes.split(","))
    specs = {s["route_id"]: s for s in json.loads((Path(recs[0]) / "specs.json").read_text())}
    cur = B.kucoin_fees()
    taxes = B.load_taxes([str(ROOT / "audit3/candidates/tax_from_scan.json"),
                          str(ROOT / "audit3/candidates/tax_lookup.json")])
    jx = {}
    jpath = ROOT / "audit3/replay/results/jupiter_excess.json"
    for v in json.loads(jpath.read_text())["summary"].values():
        if abs(v["usd"] - 100.0) < 1e-6:
            jx[v["mint"]] = (v["excess_buy"], v["excess_sell"])
    wanted = {rid for rid in routes if rid in specs and (specs[rid]["venue"] != "kucoin" or specs[rid].get("source") == "scan")}
    scan_fee = {}
    if wanted:
        with open(ROOT / "audit3/venues_full.jsonl", encoding="utf-8") as fh:
            for line in fh:
                if '"withdraw_fee_usd"' not in line or '"route"' not in line[:30]:
                    continue
                r = json.loads(line)
                if r.get("route_id") in wanted and r.get("withdraw_fee_usd"):
                    scan_fee[r["route_id"]] = r["withdraw_fee_usd"]
    per_route = json.loads(Path(args.excess).read_text()) if args.excess else {}
    jobs = []
    for rid in routes:
        if rid not in specs:
            print("unknown route", rid)
            continue
        spec = dict(specs[rid])
        if rid in scan_fee:
            spec["withdraw_fee_usd"] = scan_fee[rid]
        spec["_fees"] = B.fee_for(spec, cur)
        spec["_tax"] = B.tax_for(spec, taxes)
        spec["_bridge_units"] = bridge_fee_units(spec, cur)
        if spec["chain"] == "solana" and jx:
            spec["_dex_extra"] = jx.get(spec.get("base_address"))
            if per_route and rid in per_route:
                spec["_dex_extra"] = tuple(per_route[rid][:2])
        jobs.append((rid, recs, spec, args.variants.split(",")))
    out = {}
    with mp.Pool(args.workers) as pool:
        for rid, res in pool.imap_unordered(work, jobs):
            out[rid] = res
            v = res.get("v", {})
            print(rid[:55], {k: (x.get("net") if "inv" in VARIANTS[k][1] else x.get("arrived") or x.get("delivered"))
                              for k, x in v.items()}, res.get("seconds"), flush=True)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
