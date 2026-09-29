"""Run the audit4 replay over a recording (or several joined) with multiprocessing.

    venv/Scripts/python.exe audit4/replay4/run.py --rec audit3/recordings/b2,audit3/recordings/b2b \
        --set full --out audit4/results/b2_full.json --workers 8 [--routes ids.txt] [--limit N]

Per route: rows loaded once (and KuCoin book events), every variant of the set
run on them; the output holds each route's static facts and per-variant
summaries, plus the trade list of the REAL variant.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from data import load_events, load_rows, load_specs  # noqa: E402
from sim import RouteSim  # noqa: E402
from forensics import route_forensics  # noqa: E402
import variants as V  # noqa: E402

ROOT = HERE.parents[1]

_G: dict = {}


def load_taxes() -> dict:
    """Transfer-tax readings: GoPlus via the 09-26 audit's scan and look-ups
    (data only), overridden by this audit's own look-ups where present."""
    out = {}
    for p in (ROOT / "audit3/candidates/tax_from_scan.json", ROOT / "audit3/candidates/tax_lookup.json",
              ROOT / "audit4/data/tax_audit4.json"):
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            for k, v in (d.get("by_token") or {}).items():
                if v and v[0] is not None:
                    out[k.lower()] = v
    return out


def load_wfees() -> dict:
    p = ROOT / "audit4/data/withdraw_fees.json"
    if not p.exists():
        return {}
    d = json.loads(p.read_text(encoding="utf-8"))
    return {(r["venue"], r["asset"], r["chain"]): (r.get("units"), r.get("usd")) for r in d}


def load_pool_fees() -> dict:
    """Chain-read pool fees (audit4/data/pool_fees.py); a V4 pool reading 0 is
    treated as unknown (a hook may charge its own fee)."""
    p = ROOT / "audit4/data/pool_fees.json"
    if not p.exists():
        return {}
    out = {}
    for k, v in json.loads(p.read_text(encoding="utf-8")).items():
        f = v.get("fee_bps")
        if f is None or (v.get("kind") == "v4" and f <= 0):
            continue
        out[k.lower()] = f / 1e4
    return out


def load_pool_meta() -> dict:
    p = ROOT / "audit4/data/pool_meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _init(rec_dirs, set_name, keep_trades):
    _G["rec"] = [Path(x) for x in rec_dirs]
    _G["specs"] = load_specs(_G["rec"])
    _G["vars"] = V.SETS[set_name]
    _G["taxes"] = load_taxes()
    _G["wfees"] = load_wfees()
    _G["pfees"] = load_pool_fees()
    _G["pmeta"] = load_pool_meta()
    _G["keep"] = set(keep_trades)


def run_route(rid):
    t0 = time.time()
    spec = _G["specs"].get(rid, {})
    try:
        pf = _G["pfees"].get(f"{spec.get('chain')}|{(spec.get('pool') or '').lower()}")
        pm = _G["pmeta"].get(f"{spec.get('chain')}|{(spec.get('pool') or '').lower()}")
        pmeta = None
        if pm and spec.get("base_address"):
            pmeta = (pm["token0"].lower() == spec["base_address"].lower(), int(pm["d0"]), int(pm["d1"]), pm["kind"])
        rows, meta = load_rows(_G["rec"], rid, pf, pmeta)
    except Exception as exc:  # noqa: BLE001
        return rid, {"error": f"load: {exc!r}"}
    if not rows or meta is None:
        return rid, {"error": "no rows"}
    if (meta.get("chain") or spec.get("chain")) == "solana":
        return rid, {"error": "solana: priced by the trigger test, not replayed"}
    ev = None
    if meta.get("venue") == "kucoin":
        ev = load_events(_G["rec"], meta["symbol"])
    addr = (spec.get("base_address") or "").lower()
    tx = _G["taxes"].get(f"{meta.get('chain')}|{addr}")
    tax = (float(tx[0] or 0.0), float(tx[1] or 0.0)) if tx else (0.0, 0.0)
    out = {
        "venue": meta.get("venue"), "symbol": meta.get("symbol"), "chain": meta.get("chain"),
        "strategy": meta.get("strategy"), "token": meta.get("token"), "pool": spec.get("pool"),
        "base_address": addr, "source": spec.get("source"), "depth_source": meta.get("depth_source"),
        "rows": len(rows), "first": rows[0].t, "last": rows[-1].t, "events": ev is not None,
        "tax": list(tax), "tax_source": (tx[2] if tx else "none"),
        "cex_fee_bps": meta.get("cex_taker_fee_bps"), "discount": meta.get("kcs_discount"),
        "dex_fee_bps": meta.get("dex_fee_bps"), "dex_fee_chain_bps": None if pf is None else round(pf * 1e4, 3),
        "cells": {},
    }
    try:
        out["forensics"] = route_forensics(rows, meta, spec, tax)
    except Exception as exc:  # noqa: BLE001
        out["forensics"] = {"error": repr(exc)}
    for v in _G["vars"]:
        try:
            s = RouteSim(rows, meta, spec, v, events=ev, tax=tax, wfee=_G["wfees"]).run()
            out["cells"][v.name] = s.summary()
            if v.name in _G["keep"]:
                out.setdefault("trades", {})[v.name] = [
                    [round(x.t, 3), x.direction, round(x.qty, 8), round(x.notional, 4), round(x.decided, 5),
                     round(x.realised, 5), x.reverted, round(x.unfilled, 8),
                     None if x.still6 is None else round(x.still6, 3), round(x.land_dt, 2),
                     round(x.edge_bps, 2)] for x in s.trades]
        except Exception as exc:  # noqa: BLE001
            import traceback
            out["cells"][v.name] = {"error": repr(exc), "tb": traceback.format_exc()[-1500:]}
    out["seconds"] = round(time.time() - t0, 1)
    return rid, out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", required=True, help="comma list of recording directories (joined)")
    ap.add_argument("--set", default="core")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--routes", default=None, help="file of route ids (default: all in specs)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--keep-trades", default="REAL,LOOSE,LOOSE_cex_first,X_instant,ENGINE_LIKE")
    args = ap.parse_args(argv)
    rec = [x.strip() for x in args.rec.split(",") if x.strip()]
    specs = load_specs([Path(x) for x in rec])
    if args.routes:
        ids = [l.strip() for l in open(args.routes, encoding="utf-8") if l.strip()]
    else:
        ids = sorted(specs)
    ids = [r for r in ids if specs.get(r, {}).get("chain") != "solana"]
    if args.limit:
        ids = ids[: args.limit]
    t0 = time.time()
    res = {}
    keep = [x for x in args.keep_trades.split(",") if x]
    with mp.Pool(args.workers, initializer=_init, initargs=(rec, args.set, keep)) as pool:
        for k, (rid, out) in enumerate(pool.imap_unordered(run_route, ids, chunksize=1)):
            res[rid] = out
            if (k + 1) % 25 == 0 or k + 1 == len(ids):
                print(f"{k + 1}/{len(ids)} routes, {time.time() - t0:.0f} s", flush=True)
    doc = {"recording": rec, "set": args.set,
           "variants": {v.name: {k: (vv if not isinstance(vv, dict) else vv) for k, vv in v.__dict__.items()}
                        for v in V.SETS[args.set]},
           "routes": res}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(doc), encoding="utf-8")
    print(f"wrote {args.out} ({len(res)} routes) in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
