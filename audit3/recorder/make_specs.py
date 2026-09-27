"""Build recorder specs from engine route ids and/or scanner route rows.

    python audit3/recorder/make_specs.py --engine-routes ids.txt \
        --scan-routes scan_ids.txt --scan-file audit3/venues_full.jsonl \
        --out audit3/recorder/specs_batch1.json

Engine routes come from audit3/engine_full/routes_at_start.jsonl (pool,
fee, TVL, class fees, depth ceiling); scanner routes from the latest row of
each route id in the scan file (pool, token address, counter, fee, TVL).
The pool's base/quote token addresses are resolved on chain (token0,
token1, symbol) with one multicall per chain. Read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import aiohttp
from eth_abi import decode, encode

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from record import MULTICALL3, RPCS, SEL, Chain  # noqa: E402

SYMBOL = bytes.fromhex("95d89b41")
STABLES = {"USDT", "USDC", "BUSD", "FDUSD", "USD1", "DAI", "USDS", "USDBC", "USDC.E", "USDT0"}
WRAPPED = {"WBNB": "BNB", "WETH": "ETH", "WAVAX": "AVAX", "BNB": "BNB", "ETH": "ETH"}
BRIDGE_SYMBOL = {  # venue -> native -> symbol format
    "kucoin": lambda n: f"{n}-USDT", "mexc": lambda n: f"{n}USDT", "gate": lambda n: f"{n}_USDT",
    "bitget": lambda n: f"{n}USDT", "htx": lambda n: f"{n.lower()}usdt", "bingx": lambda n: f"{n}-USDT",
    "bybit": lambda n: f"{n}USDT", "okx": lambda n: f"{n}-USDT",
}


def _sym(b: bytes) -> str:
    try:
        if len(b) >= 96:
            (s,) = decode(["string"], b)
            return s
        return b.rstrip(b"\x00").decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return "?"


async def resolve(session, chain: str, pools: list[str]) -> dict:
    ch = Chain(session, chain)
    calls = []
    for p in pools:
        calls += [(p, SEL["token0"]), (p, SEL["token1"])]
    out = await ch.multicall(calls)
    tokens = {}
    for k, p in enumerate(pools):
        ok0, b0 = out[2 * k]
        ok1, b1 = out[2 * k + 1]
        if ok0 and ok1 and len(b0) >= 32 and len(b1) >= 32:
            tokens[p] = ("0x" + b0[12:32].hex(), "0x" + b1[12:32].hex())
    uniq = sorted({t for pair in tokens.values() for t in pair})
    syms = await ch.multicall([(t, SYMBOL) for t in uniq])
    names = {t: _sym(b) if ok else "?" for t, (ok, b) in zip(uniq, syms)}
    return {p: {"token0": a, "token1": b, "sym0": names[a], "sym1": names[b]} for p, (a, b) in tokens.items()}


def _route_records(paths: list[str]) -> dict:
    """Route.as_dict() records from routes_at_start.jsonl or discover routes.json files."""
    routes = {}
    for path in paths:
        text = Path(path).read_text(encoding="utf-8")
        if path.endswith(".jsonl"):
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            items = json.loads(text)["routes"]
        for r in items:
            routes.setdefault(r["route_id"], r)
    return routes


def engine_specs(route_ids: list[str], route_files: list[str] | None = None) -> list[dict]:
    routes = _route_records(route_files or [str(ROOT / "audit3/engine_full/routes_at_start.jsonl")])
    out = []
    for rid in route_ids:
        r = routes.get(rid)
        if r is None:
            print(f"not in engine routes: {rid}", file=sys.stderr)
            continue
        p = r["pool"]
        base_sym, quote_sym = p["pair"].split("/")[0], p["pair"].split("/")[-1]
        tri = r["strategy"] == "triangular"
        out.append({
            "route_id": rid, "venue": "kucoin", "symbol": r["cex_symbol"],
            "bridge_symbol": r.get("bridge_symbol") or None, "token": r["token"],
            "strategy": r["strategy"], "chain": p["chain"], "pool": p["pair_address"],
            "dex": p["dex"], "_base_sym": base_sym, "_quote_sym": quote_sym,
            "quote_usd": "bridge" if tri else "peg", "fee_bps": p["fee_bps"],
            "tvl_usd": p["liquidity_usd"], "cex_taker_fee_bps": r["cex_taker_fee_bps"],
            "bridge_taker_fee_bps": r.get("bridge_taker_fee_bps") or 0.0, "discount": 0.2,
            "max_notional_usd": r.get("max_notional_usd"),
            "needs_stable_conversion": bool(r.get("needs_stable_conversion")),
            "source": "engine",
        })
    return out


def scan_specs(route_ids: list[str], scan_file: Path, discount: bool = True) -> list[dict]:
    wanted = set(route_ids)
    latest = {}
    evidence: dict = {}
    with scan_file.open(encoding="utf-8") as fh:
        for line in fh:
            # the scanner writes compact and spaced JSON; prefilter on the id
            if not any(w in line for w in wanted):
                continue
            r = json.loads(line)
            if r.get("type") == "route" and r.get("route_id") in wanted:
                latest[r["route_id"]] = r
                if r.get("open"):
                    evidence[r["route_id"]] = evidence.get(r["route_id"], 0) + 1
    discounts = {"kucoin": 0.20, "mexc": 0.20, "bitget": 0.20, "htx": 0.25}
    out = []
    for rid in route_ids:
        r = latest.get(rid)
        if r is None:
            print(f"not in scan file: {rid}", file=sys.stderr)
            continue
        venue = r["venue"]
        disc = discounts.get(venue, 0.0) if discount else 0.0
        counter = (r.get("counter") or "").upper()
        tri = counter not in STABLES
        native = WRAPPED.get(counter)
        taker_after = float(r.get("taker_fee_bps") or 10.0)
        out.append({
            "route_id": rid, "venue": venue, "symbol": r["symbol"],
            "bridge_symbol": BRIDGE_SYMBOL[venue](native) if tri and native else None,
            "token": r["base"], "strategy": "triangular" if tri else "two_point",
            "chain": r["chain"], "pool": r["pool"], "dex": r.get("dex"),
            "base_address": r["token"], "quote_usd": "bridge" if tri else "peg",
            "fee_bps": float(r.get("dex_fee_bps") or 30.0), "tvl_usd": r.get("liquidity_usd"),
            # the scan row carries the fee after any discount; store the class fee
            "cex_taker_fee_bps": taker_after / (1 - disc) if disc < 1 else taker_after,
            "bridge_taker_fee_bps": 10.0, "discount": disc, "max_notional_usd": None,
            "needs_stable_conversion": counter in ("USDC", "USD1", "FDUSD") and venue != "x",
            "source": "scan", "transfers": r.get("transfers"), "evidence": evidence.get(rid, 0),
        })
    return out


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine-routes", default=None, help="file with engine route ids, one per line")
    ap.add_argument("--scan-routes", default=None, help="file with scanner route ids, one per line")
    ap.add_argument("--scan-file", default="audit3/venues_full.jsonl")
    ap.add_argument("--route-files", default=None,
                    help="comma list of routes_at_start.jsonl / discover routes.json files for --engine-routes")
    ap.add_argument("--source-label", default="engine", help="label stored in each engine-route spec")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    specs = []
    if args.engine_routes:
        specs += engine_specs([l.strip() for l in open(args.engine_routes, encoding="utf-8") if l.strip()],
                              args.route_files.split(",") if args.route_files else None)
        for sp in specs:
            sp["source"] = args.source_label
    if args.scan_routes:
        specs += scan_specs([l.strip() for l in open(args.scan_routes, encoding="utf-8") if l.strip()],
                            Path(args.scan_file))
    async with aiohttp.ClientSession() as session:
        for chain in sorted({s["chain"] for s in specs}):
            if chain not in RPCS:
                print(f"no RPC for {chain}: dropping {sum(1 for s in specs if s['chain'] == chain)} spec(s)",
                      file=sys.stderr)
                continue
            pools = sorted({s["pool"].lower() for s in specs if s["chain"] == chain and s["pool"].startswith("0x")
                            and len(s["pool"]) == 42})
            info = await resolve(session, chain, pools)
            for s in specs:
                if s["chain"] != chain:
                    continue
                m = info.get(s["pool"].lower())
                if m is None:
                    s["_drop"] = "pool unreadable (not a V2/V3 pair contract?)"
                    continue
                if "base_address" not in s:
                    b = s["_base_sym"].upper()
                    if m["sym0"].upper() == b or m["sym1"].upper() == s["_quote_sym"].upper():
                        s["base_address"] = m["token0"]
                        s["quote_address"] = m["token1"]
                    else:
                        s["base_address"] = m["token1"]
                        s["quote_address"] = m["token0"]
                else:
                    s["quote_address"] = m["token1"] if m["token0"].lower() == s["base_address"].lower() else m["token0"]
    for s in specs:
        if s["chain"] == "solana":
            # priced from Jupiter's USD price by the recorder (no pool read)
            s["strategy"], s["quote_usd"], s["bridge_symbol"] = "two_point", "peg", None
            s["depth_status"] = "jupiter_price_only"
    kept = [s for s in specs if "_drop" not in s and s.get("base_address")
            and (s["chain"] in RPCS or s["chain"] == "solana")]
    for s in specs:
        if "_drop" in s:
            print(f"dropped {s['route_id']}: {s['_drop']}", file=sys.stderr)
    Path(args.out).write_text(json.dumps(kept, indent=1))
    print(f"{len(kept)} spec(s) written to {args.out} ({len(specs) - len(kept)} dropped)")
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
