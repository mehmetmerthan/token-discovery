"""Replay every route of a recorder batch in parallel.

    python audit3/replay/run_batch.py audit3/recordings/b1 --out audit3/replay/results/b1.json \
        [--workers 4] [--screen engine,arrive,strict,inv_1000] [--full core]

Each route file is replayed with the ``--screen`` cells; routes with at
least one trade in any screen cell are replayed again with the ``--full``
group (all cells of run_replay.CELLS), with six poll phases of the engine
cell. KuCoin routes use arrival fills from the batch's event log. Inventory
cells use the venue's published withdrawal fee where known (KuCoin
currencies for KuCoin routes; the scan's figure for venues that publish it),
otherwise $1 for the token and $1 for USDT, labelled ``assumed``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing as mp
import statistics
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

import replay3 as R  # noqa: E402
from run_replay import CELLS, CHAIN_LATENCY, GROUPS, safe_name, summarise, symbol_of  # noqa: E402


def kucoin_fees() -> dict:
    url = "https://api.kucoin.com/api/v3/currencies"
    path = ROOT / "data" / "cache" / f"{hashlib.sha256(url.encode()).hexdigest()[:32]}.json"
    try:
        return {c["currency"]: c for c in json.loads(path.read_text())["data"]}
    except Exception:  # noqa: BLE001
        return {}


CHAIN_IDS = {"bsc": ("bsc", "bep20"), "ethereum": ("eth", "erc20"), "base": ("base",),
             "arbitrum": ("arbitrum", "arb"), "optimism": ("optimism", "op"), "avalanche": ("avaxc", "avax")}


def fee_for(spec: dict, cur: dict) -> dict:
    out = {"withdraw_s": 900.0, "deposit_s": 600.0, "fee_source": "assumed"}
    if spec["venue"] == "kucoin" and spec["chain"] in CHAIN_IDS:
        c = cur.get(spec["token"]) or {}
        for ch in c.get("chains") or []:
            if (ch.get("chainId") or "").lower() in CHAIN_IDS[spec["chain"]]:
                out["token_units"] = float(ch.get("withdrawalMinFee") or 0)
                out["fee_source"] = "kucoin"
        usdt = cur.get("USDT") or {}
        for ch in usdt.get("chains") or []:
            if (ch.get("chainId") or "").lower() in CHAIN_IDS[spec["chain"]]:
                out["quote_units"] = float(ch.get("withdrawalMinFee") or 1.0)
    elif spec.get("withdraw_fee_usd"):
        out["token_usd"] = float(spec["withdraw_fee_usd"])
        out["fee_source"] = "scan"
    return out


def load_taxes(paths) -> dict:
    """``{"chain|address": [buy, sell, source, blocked]}``: the scan's GoPlus
    readings, overridden by tax_lookup.py where the scan had no figure."""
    merged: dict = {}
    for p in paths:
        if not p or not Path(p).exists():
            continue
        for key, v in json.loads(Path(p).read_text())["by_token"].items():
            v = list(v) + [""] * (4 - len(v))
            old = merged.get(key)
            if old is None or old[0] is None or old[1] is None:
                merged[key] = v
    return merged


def tax_for(spec: dict, taxes: dict) -> dict:
    addr = spec.get("base_address") or ""
    key = spec["chain"] + "|" + (addr if spec["chain"] == "solana" else addr.lower())
    v = taxes.get(key) or taxes.get(spec["chain"] + "|" + addr.lower())
    if v is None:
        return {"tax_buy": 0.0, "tax_sell": 0.0, "tax_source": "none", "tax_blocked": ""}
    known = v[0] is not None and v[1] is not None
    return {"tax_buy": float(v[0] or 0.0), "tax_sell": float(v[1] or 0.0),
            "tax_source": v[2] if known else f"unpriced:{v[2]}", "tax_blocked": v[3] or ""}


def work(job):
    path, spec, events_path, screen, full = job
    t0 = time.time()
    # a recording split over several directories (a restart) is one recording:
    # ``path`` and ``events_path`` may be lists, joined per route in time order
    paths = path if isinstance(path, list) else [path]
    try:
        data: dict = {}
        for p in paths:
            for rid, rows in R.load(Path(p)).items():
                data.setdefault(rid, []).extend(rows)
        for rid in data:
            data[rid].sort(key=lambda row: row.t)
    except Exception as exc:  # noqa: BLE001
        return {"file": str(path), "error": repr(exc)[:200]}
    events = {}
    ev_paths = events_path if isinstance(events_path, list) else ([events_path] if events_path else [])
    for p in ev_paths:
        if p and Path(p).exists():
            for sym, (ts, bs, as_) in R.load_events(Path(p)).items():
                t, b, a = events.setdefault(sym, ([], [], []))
                t.extend(ts)
                b.extend(bs)
                a.extend(as_)
    for sym, (t, b, a) in list(events.items()):
        order = sorted(range(len(t)), key=t.__getitem__)
        events[sym] = ([t[i] for i in order], [b[i] for i in order], [a[i] for i in order])
    out = {}
    for rid, rows in data.items():
        if len(rows) < 60:
            continue
        tri = R.STRATEGY.get(rid) == "triangular" or "|triangular|" in rid
        f = dict(spec.get("_fees") or {})
        mid0 = 0.5 * (rows[0].bids[0][0] + rows[0].asks[0][0])
        tok_usd = f.get("token_usd", f.get("token_units", 0.0) * mid0 if "token_units" in f else 1.0)
        quote_usd = f.get("quote_units", 1.0) * (rows[0].bridge if tri else 1.0)
        ev = events.get(symbol_of(rid)) if spec["venue"] == "kucoin" else None
        tax = spec.get("_tax") or {"tax_buy": 0.0, "tax_sell": 0.0, "tax_source": "none", "tax_blocked": ""}
        # measured Jupiter execution against the replay's Solana pool model
        # (jupiter_match.py), charged per leg like a known cost
        xb, xs = (spec.get("_dex_extra") or (0.0, 0.0))
        res = {"rows": len(rows), "hours": round((rows[-1].t - rows[0].t) / 3600, 3),
               "first": rows[0].t, "last": rows[-1].t, "venue": spec["venue"], "chain": spec["chain"],
               "symbol": spec.get("symbol"), "pool": (spec.get("pool") or "").lower(),
               "base_address": spec.get("base_address"),
               "source": spec.get("source"), "depth_status": spec.get("depth_status"),
               "fee_source": f.get("fee_source"), **tax, "dex_extra_buy_bps": xb, "dex_extra_sell_bps": xs,
               "cells": {}}

        def run(name, phase=0):
            extra = {}
            if name.endswith("_chainlat"):
                extra["latency"] = CHAIN_LATENCY.get(spec["chain"], 12.0)
            cell = replace(CELLS[name], phase=phase, withdraw_fee_token_usd=tok_usd,
                           withdraw_fee_quote_usd=quote_usd, withdraw_delay=f.get("withdraw_s", 900.0),
                           deposit_delay=f.get("deposit_s", 600.0),
                           tax_buy=tax["tax_buy"] + xb / 1e4, tax_sell=tax["tax_sell"] + xs / 1e4, **extra)
            return R.replay(rows, tri, cell, events=ev)

        traded = False
        for name in screen:
            r = run(name)
            res["cells"][name] = summarise(r)
            traded |= r["trades"] > 0
        if traded:
            for name in full:
                if name not in res["cells"]:
                    res["cells"][name] = summarise(run(name))
            ph = [summarise(run("engine", p)) for p in range(6)]
            res["phase_delivered"] = {"mean": round(statistics.mean(x["delivered"] for x in ph), 4),
                                      "min": round(min(x["delivered"] for x in ph), 4),
                                      "max": round(max(x["delivered"] for x in ph), 4)}
            # keep the engine cell's trade log for the book-behind and on-chain studies
            res["trade_log_engine"] = run("engine")["trade_log"]
            res["trade_log_arrive"] = run("arrive")["trade_log"]
            res["trade_log_live"] = run("live_ioc")["trade_log"]
        res["seconds"] = round(time.time() - t0, 1)
        out[rid] = res
    return {"file": path, "routes": out}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--screen", default="engine,arrive,strict,inv_1000,margin_10")
    ap.add_argument("--full", default="core")
    ap.add_argument("--limit", type=int, default=0, help="only the first N route files (testing)")
    ap.add_argument("--scan-file", default="audit3/venues_full.jsonl",
                    help="latest withdrawal fee per scan route (withdraw_fee_usd)")
    ap.add_argument("--taxes", default="audit3/candidates/tax_from_scan.json,audit3/candidates/tax_lookup.json",
                    help="transfer-tax readings (scan GoPlus, then tax_lookup.py)")
    ap.add_argument("--jupiter-excess", default=None,
                    help="jupiter_match.py summary: per-mint executable-vs-model excess for Solana pool legs")
    ap.add_argument("--jupiter-size", type=float, default=100.0)
    args = ap.parse_args(argv)
    recs = [Path(p) for p in args.recording.split(",")]  # several directories: one recording split by a restart
    taxes = load_taxes(args.taxes.split(","))
    jx = {}
    if args.jupiter_excess:
        for v in json.loads(Path(args.jupiter_excess).read_text())["summary"].values():
            if abs(v["usd"] - args.jupiter_size) < 1e-6:
                jx[v["mint"]] = (v["excess_buy"], v["excess_sell"])
    rec = recs[0]
    specs = {s["route_id"]: s for s in json.loads((rec / "specs.json").read_text())}
    cur = kucoin_fees()
    scan_fee = {}
    if args.scan_file and Path(args.scan_file).exists():
        wanted = {rid for rid, sp in specs.items() if sp["venue"] != "kucoin" or sp.get("source") == "scan"}
        with open(args.scan_file, encoding="utf-8") as fh:
            for line in fh:
                if '"withdraw_fee_usd"' not in line or '"route"' not in line[:30]:
                    continue
                r = json.loads(line)
                if r.get("route_id") in wanted and r.get("withdraw_fee_usd"):
                    scan_fee[r["route_id"]] = r["withdraw_fee_usd"]
        for rid, fee in scan_fee.items():
            specs[rid]["withdraw_fee_usd"] = fee
    screen = args.screen.split(",")
    full = GROUPS.get(args.full, args.full.split(","))
    jobs = []
    for rid, spec in specs.items():
        rpaths = [str(r / "rows" / f"{safe_name(rid)}.jsonl") for r in recs
                  if (r / "rows" / f"{safe_name(rid)}.jsonl").exists()]
        if not rpaths:
            continue
        spec = dict(spec)
        spec["_fees"] = fee_for(spec, cur)
        spec["_tax"] = tax_for(spec, taxes)
        if spec["chain"] == "solana" and jx:
            spec["_dex_extra"] = jx.get(spec.get("base_address"))
        evs = [str(r / "events" / f"{safe_name(spec['symbol'])}.jsonl") for r in recs
               if (r / "events" / f"{safe_name(spec['symbol'])}.jsonl").exists()]
        jobs.append((rpaths if len(rpaths) > 1 else rpaths[0], spec, evs if len(evs) > 1 else (evs[0] if evs else None),
                     screen, full))
    if args.limit:
        jobs = jobs[: args.limit]
    t0 = time.time()
    merged = {"recording": ",".join(str(r) for r in recs), "cells": {n: asdict(CELLS[n]) for n in set(screen) | set(full)}, "routes": {}}
    done = 0
    with mp.Pool(args.workers) as pool:
        for res in pool.imap_unordered(work, jobs, chunksize=1):
            done += 1
            if "error" in res:
                print("ERROR", res["file"], res["error"], flush=True)
                continue
            merged["routes"].update(res["routes"])
            for rid, r in res["routes"].items():
                e = r["cells"].get("engine", {})
                if e.get("trades"):
                    a = r["cells"].get("arrive", {})
                    print(f"[{done}/{len(jobs)}] {rid[:60]:60} {r['hours']:.1f} h engine {e['trades']} tr "
                          f"${e['delivered']:.2f} arrive ${a.get('arrived') or 0:.2f} pass {e['pass']} "
                          f"tax {r['tax_buy']:.3f}/{r['tax_sell']:.3f} {r['tax_source']}", flush=True)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(merged))
    print(f"{len(merged['routes'])} routes replayed from {len(jobs)} files in {time.time() - t0:.0f} s -> {args.out}")


if __name__ == "__main__":
    main()
